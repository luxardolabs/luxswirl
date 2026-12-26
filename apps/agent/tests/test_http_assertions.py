"""An http check judges what the page holds: its title and its body, by the list
`assertions`. A page that answers 200 with the wrong content is down."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent.check_manager import CheckManager
from app.checks import http as http_check
from app.checks._assertions import page_title
from app.checks.base import CheckConfigError
from app.checks.http import HTTPCheck
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_ASSERTIONS
from app.shared.check_error import CheckFailureKind

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]

PAGE = (
    "<html><head><title>\n Fish &amp;\n Chips </title></head>"
    "<body>Welcome &amp; enjoy</body></html>"
)


def _entry(on: str, op: str, value: str) -> dict[str, str]:
    return {"on": on, "op": op, "value": value}


def matching(pattern: str) -> list[dict[str, str]]:
    """The list that asks whether the body matches `pattern`."""
    return [_entry("body", "matches", pattern)]


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    content: str | bytes,
    *assertions: dict[str, str],
    status: int = 200,
    content_type: str | None = "text/html; charset=utf-8",
) -> dict[str, Any]:
    """Load a check as the server serves it, and run it against one answer."""
    body = content.encode() if isinstance(content, str) else content
    headers = {"Content-Type": content_type} if content_type else {}

    async def answer(*_: Any, **__: Any) -> httpx.Response:
        return httpx.Response(status, content=body, headers=headers)

    monkeypatch.setattr(http_check, "ssrf_guarded_send", answer)
    manager = CheckManager(
        config={},
        cache_file=Path("/nonexistent"),
        credentials=None,
        on_orphaned_agent=None,
    )
    manager.register_check_type("http", HTTPCheck)
    cfg = {
        "id": str(uuid4()),
        "display_name": "page",
        "check_type": "http",
        "target": "http://192.0.2.10/",
        "assertions": list(assertions),
    }

    async def fetch() -> list[dict[str, Any]]:
        return [cfg]

    monkeypatch.setattr(manager, "fetch_checks_from_server", fetch)
    monkeypatch.setattr(manager, "save_checks_cache", lambda *_: None)
    (check,) = await manager.load_checks()
    return await check.run()


HOLDS = [
    ("title", "contains", "Fish & Chips"),
    ("title", "not_contains", "Sign in"),
    ("title", "matches", r"^Fish . Chips$"),
    ("body", "contains", "Welcome"),
    # The body is searched as it was sent.
    ("body", "contains", "Welcome &amp; enjoy"),
    ("body", "not_contains", "Welcome & enjoy"),
    ("body", "not_contains", "welcome"),
    ("body", "matches", "(?i)welcome"),
    ("body", "matches", r"Wel\w+"),
]


@pytest.mark.parametrize(("on", "op", "value"), HOLDS)
async def test_a_page_that_holds_what_is_asserted_passes(
    monkeypatch: pytest.MonkeyPatch, on: str, op: str, value: str
) -> None:
    result = await _run(monkeypatch, PAGE, _entry(on, op, value))

    assert result["success"] is True, result.get("error")


FAILS = [
    (
        ("title", "contains", "Shop"),
        'the title does not contain "Shop": it is "Fish & Chips"',
    ),
    (
        ("title", "not_contains", "Fish"),
        'the title contains "Fish": it is "Fish & Chips"',
    ),
    (
        ("title", "matches", "^Shop"),
        'the title does not match "^Shop": it is "Fish & Chips"',
    ),
    (("body", "contains", "Shop"), 'the body does not contain "Shop"'),
    (("body", "not_contains", "enjoy"), 'the body contains "enjoy"'),
    (("body", "matches", "Sh.p"), 'the body does not match "Sh.p"'),
]


@pytest.mark.parametrize(("entry", "said"), FAILS)
async def test_a_failure_names_the_assertion(
    monkeypatch: pytest.MonkeyPatch, entry: tuple[str, str, str], said: str
) -> None:
    result = await _run(
        monkeypatch, PAGE, _entry("body", "contains", "Welcome"), _entry(*entry)
    )

    assert result["success"] is False
    assert result["error"] == f"Assertion 2: {said}"
    assert result["error_kind"] == CheckFailureKind.CONTENT_MISMATCH


async def test_every_failed_assertion_is_named_beside_a_wrong_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _run(
        monkeypatch,
        PAGE,
        _entry("body", "contains", "a"),
        _entry("body", "contains", "zz"),
        _entry("body", "not_contains", "a"),
        status=503,
    )

    assert result["error"].split("; ") == [
        "Status code 503 != expected 200",
        'Assertion 2: the body does not contain "zz"',
        'Assertion 3: the body contains "a"',
    ]
    assert result["error_kind"] == CheckFailureKind.HTTP_STATUS


async def test_an_empty_answer_holds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    missing = await _run(monkeypatch, "", _entry("body", "contains", "x"))
    untitled = await _run(monkeypatch, "", _entry("title", "contains", "x"))
    absent = await _run(monkeypatch, "", _entry("body", "not_contains", "x"))

    assert missing["error"] == 'Assertion 1: the body does not contain "x": it is empty'
    assert untitled["error"].endswith("the page has none")
    assert absent["success"] is True


@pytest.mark.parametrize(
    ("page", "title"),
    [
        ("<TITLE lang=en>A</TITLE>", "A"),
        ("<!-- <title>old</title> --><title>A</title>", "A"),
        ("<script>x='<title>js</title>'</script><title>A</title>", "A"),
        ("<svg><title>icon</title></svg>", None),
        ("<title></title>", ""),
        ("<title>A", "A"),
        ("<title>&lt;b&gt;A&#8203;</title>", "<b>A\u200b"),
        ("<titles>A</titles>", None),
        ("<title", None),
        ('{"title": "A"}', None),
    ],
)
def test_the_title_is_the_pages_own(page: str, title: str | None) -> None:
    assert page_title(page) == title


@pytest.mark.parametrize(
    "opened",
    ["<title", "<title ", "<titlex", "<!--", "<script>", "<svg ", "<title>", "</title"],
)
def test_no_page_is_read_twice_for_its_title(opened: str) -> None:
    """A page of a tag opened again and again takes no square of its length."""
    page = opened * 400_000 + ">"
    begun = time.monotonic()
    page_title(page)

    assert time.monotonic() - begun < 2


CAFE = "<meta charset={}><title>Caf\u00e9</title>"


@pytest.mark.parametrize(
    ("sent", "content_type"),
    [
        (CAFE.format("x").encode("cp1252"), "text/html; charset=windows-1252"),
        (CAFE.format("windows-1252").encode("cp1252"), "text/html"),
        (CAFE.format("'windows-1252'").encode("cp1252"), None),
        # The headers win over the page's own word, as in a browser.
        (CAFE.format("windows-1252").encode(), "text/html; charset=utf-8"),
        # A declaration that names no charset, or one the page cannot be in.
        (CAFE.format("zlib").encode(), "text/html"),
        (CAFE.format("utf-16").encode(), "text/html"),
        (CAFE.format("x").encode(), "text/html; charset=nonsense"),
    ],
)
async def test_the_text_is_read_by_the_charset_it_was_sent_in(
    monkeypatch: pytest.MonkeyPatch, sent: bytes, content_type: str | None
) -> None:
    result = await _run(
        monkeypatch,
        sent,
        _entry("title", "contains", "Caf\u00e9"),
        content_type=content_type,
    )

    assert result["success"] is True, result.get("error")


async def test_what_is_quoted_of_a_title_is_short_and_on_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    title = "&#10;a\x00\x1b" + "b" * 9000
    result = await _run(
        monkeypatch, f"<title>{title}</title>", _entry("title", "contains", "zz")
    )

    assert len(result["error"]) < 300
    assert "\x1b" not in result["error"] and "\n" not in result["error"]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        "x",
        [{}],
        ["x"],
        [{"on": "head", "op": "contains", "value": "x"}],
        [{"on": "body", "op": "eq", "value": "x"}],
        [{"on": "body", "op": ["contains"], "value": "x"}],
        [{"on": "body", "op": "contains"}],
        [{"on": "body", "op": "contains", "value": " "}],
        [{"on": "body", "op": "matches", "value": "("}],
        [{"on": "body", "op": "matches", "value": "a{4294967296}"}],
        [{"on": "body", "op": "contains", "value": "x", "more": 1}],
        [{"on": "body", "op": "contains", "value": "x"}] * 21,
    ],
)
def test_a_list_nothing_can_judge_is_never_judged_by_the_status_alone(bad: Any) -> None:
    with pytest.raises(CheckConfigError):
        HTTPCheck(
            {
                "check_id": "c",
                "check_type": "http",
                "target": "http://192.0.2.10/",
                "assertions": bad,
            }
        )


def test_the_agent_says_it_can_judge_assertions() -> None:
    assert FEATURE_ASSERTIONS in AGENT_FEATURES
