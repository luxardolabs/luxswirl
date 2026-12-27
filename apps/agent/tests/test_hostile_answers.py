"""What an http or json check does with a hostile or odd answer, or a pattern that
takes long to read: it fails by name, and no other task of the agent waits."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest
from app.checks import http as http_check
from app.checks import json as json_check
from app.checks._charset import declared_charset
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.check_assertion import parse_assertions
from test_answer_processes import _longest_pause

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]


def _matches(value: str) -> dict[str, str]:
    return {"on": "body", "op": "matches", "value": value}


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    body: bytes,
    *assertions: dict[str, Any],
    status: int = 200,
    content_type: str = "text/html",
    **fields: Any,
) -> dict[str, Any]:
    async def send(*_: Any, **__: Any) -> httpx.Response:
        return httpx.Response(
            status, content=body, headers={"Content-Type": content_type}
        )

    module, check = (
        (http_check, HTTPCheck) if kind == "http" else (json_check, JSONCheck)
    )
    monkeypatch.setattr(module, "ssrf_guarded_send", send)
    cfg = {
        "check_id": "c",
        "name": "c",
        "check_type": kind,
        "target": "http://192.0.2.10/",
        "timeout": 20,
        **({"assertions": list(assertions)} if assertions else {}),
        **fields,
    }
    return await check(cfg).run()


@pytest.mark.parametrize(
    "piece", ["[a-z]", "[!-\uffff]"], ids=["control", "wide_class"]
)
def test_a_list_of_patterns_is_read_in_a_moment(piece: str) -> None:
    """The agent and the server both read it on their event loops."""
    many = (500 - 6) // len(piece)
    asked = [_matches(f"(?i){n:02}" + piece * many) for n in range(20)]
    began = time.thread_time()
    parse_assertions(asked)
    assert time.thread_time() - began < 1.0


@pytest.mark.parametrize("hostile", [False, True], ids=["control", "hostile"])
def test_the_start_of_a_page_is_read_in_a_moment(hostile: bool) -> None:
    page = (b"<meta " * 60 + b"charset=") if hostile else b"<meta charset=utf-8>"
    page += b" " * (1024 - len(page))
    spent = []
    for _ in range(3):
        began = time.thread_time()
        declared_charset(page)
        spent.append(time.thread_time() - began)
    assert min(spent) < 0.05


@pytest.mark.parametrize("found", ["5", "NaN"], ids=["control", "nan"])
async def test_a_time_that_is_no_number_fails_by_name(
    monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    result = await _run(
        monkeypatch,
        "json",
        b'{"at": ' + found.encode() + b"}",
        {"query": "at", "op": "age_lt", "value": "10m"},
    )
    assert result["success"] is False
    assert "Assertion 1" in result["error"]


@pytest.mark.parametrize("kind", ["http", "json"])
@pytest.mark.parametrize("charset", ["utf-8", "utf-16", "utf-32"])
async def test_a_kept_answer_never_costs_the_result(
    monkeypatch: pytest.MonkeyPatch, kind: str, charset: str
) -> None:
    result = await _run(
        monkeypatch,
        kind,
        b"<h1>Internal error</h1>",
        status=500,
        content_type=f"text/html; charset={charset}",
        keep_failed_answer=True,
        json_path="a",
        expected_value="1",
    )
    assert "500" in result["error"]


@pytest.mark.parametrize("charset", ["utf-16", "utf-32"])
async def test_the_same_answer_not_kept(
    monkeypatch: pytest.MonkeyPatch, charset: str
) -> None:
    result = await _run(
        monkeypatch,
        "http",
        b"<h1>Internal error</h1>",
        status=500,
        content_type=f"text/html; charset={charset}",
    )
    assert "500" in result["error"]


@pytest.mark.parametrize("digits", [300, 400], ids=["control", "long"])
async def test_a_number_never_matches_words_it_does_not_hold(
    monkeypatch: pytest.MonkeyPatch, digits: int
) -> None:
    result = await _run(
        monkeypatch,
        "json",
        b'{"a": ' + b"9" * digits + b"}",
        {"query": "a", "op": "matches", "value": "number|digits"},
    )
    assert result["success"] is False


@pytest.mark.parametrize("query", ["token", "$number(token)"], ids=["control", "cast"])
async def test_a_failure_quotes_little_of_a_text(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    result = await _run(
        monkeypatch,
        "json",
        b'{"token": "' + b"S" * 3000 + b'"}',
        {"query": query, "op": "gt", "value": "5"},
    )
    assert result["success"] is False
    assert result["error"].count("S") <= 210, len(result["error"])


@pytest.mark.parametrize("found", ["5", "NaN"], ids=["control", "nan"])
async def test_a_long_answers_time_that_is_no_number_fails_by_name(
    monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    """The same in the process that reads long answers."""
    result = await _run(
        monkeypatch,
        "json",
        b'{"at": ' + found.encode() + b', "x": "' + b"y" * 70_000 + b'"}',
        {"query": "at", "op": "age_lt", "value": "10m"},
    )
    assert "Assertion 1" in result["error"]


@pytest.mark.parametrize("piece", ["[a-z]", "[!-\uffff]"], ids=["control", "wide"])
async def test_no_pattern_holds_up_the_agents_other_tasks(
    monkeypatch: pytest.MonkeyPatch, piece: str
) -> None:
    """The longest wait of another task while one check runs."""
    many = (500 - 6) // len(piece)
    asked = [_matches(f"(?i){n:02}x" + piece * (many - 1)) for n in range(20)]

    async def run() -> None:
        await asyncio.sleep(0.05)  # The other task is running by now.
        await _run(monkeypatch, "http", b"hello", *asked, timeout=60)

    pause, _ = await _longest_pause(run())
    assert pause < 1.5


@pytest.mark.parametrize("body", ["{}", '{"x": "' + "y" * 70_000 + '"}'])
@pytest.mark.parametrize("kind", ["http", "json"])
async def test_a_pattern_only_compiling_refuses_is_named(
    monkeypatch: pytest.MonkeyPatch, kind: str, body: str
) -> None:
    entry = {"op": "matches", "value": "(?<=a+)b"}
    good = {"op": "contains", "value": "{" if kind == "http" else "o"}
    asked = (
        [{"on": "body", **good}, {"on": "body", **entry}]
        if kind == "http"
        else [
            {"query": "'no'", **good},
            {"query": "'b'", **entry},
        ]
    )
    result = await _run(monkeypatch, kind, body.encode(), *asked)

    assert result["error"].startswith(
        'Assertion 2: the pattern "(?<=a+)b" cannot be read: '
    )
    assert result["error_kind"] == "invalid_config"


async def test_a_query_holding_a_pattern_is_never_read_in_the_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = "$contains(a, /" + "[!-\uffff]" * 90 + "/i)"

    async def run() -> None:
        await asyncio.sleep(0.05)
        await _run(
            monkeypatch,
            "json",
            b'{"a": "x"}',
            *[{"query": query, "op": "eq", "value": "true"}] * 10,
            timeout=60,
        )

    pause, _ = await _longest_pause(run())
    assert pause < 1.5


@pytest.mark.parametrize(
    "literal", ["b" * 4, "b" * 430, "\x01" * 430], ids=["control", "text", "escaped"]
)
async def test_text_a_query_writes_itself_never_holds_up_the_agent(
    monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    """The answer is 361 bytes of `[1,1,...]`; the query says a text once per item."""
    items = 40 if literal[0] == "\x01" else 180
    body = json.dumps([1] * items, separators=(",", ":")).encode()
    began = time.thread_time()
    done = await _run(
        monkeypatch,
        "json",
        body,
        {"query": f'$string(*.$string("{literal}"))', "op": "matches", "value": ".*z"},
        content_type="application/json",
        timeout=60,
    )
    spent = time.thread_time() - began
    assert done["success"] is False
    assert spent < 0.7, f"the event loop's own thread spent {spent:.2f} s"


@pytest.mark.parametrize("op", ["exists", "not_empty", "ne"])
@pytest.mark.parametrize("query", ["$count(gone.x) > 0 ? 1", "$count", "$sum"])
async def test_a_query_that_finds_no_value_never_passes(
    monkeypatch: pytest.MonkeyPatch, query: str, op: str
) -> None:
    """The first is a control: it finds nothing. A function named and not called is
    no value of the answer either."""
    entry: dict[str, Any] = {"query": query, "op": op}
    if op == "ne":
        entry["value"] = "0"
    done = await _run(
        monkeypatch, "json", b'{"a": 1}', entry, content_type="application/json"
    )
    assert done["success"] is False, done


@pytest.mark.parametrize("found", ["[1, 2]", '{"b": 1}'])
async def test_several_values_never_pass_for_a_different_one(
    monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    done = await _run(
        monkeypatch,
        "json",
        b'{"a": ' + found.encode() + b"}",
        {"query": "a", "op": "ne", "value": "1"},
    )
    assert done["error"].startswith('Assertion 1: a cannot be compared with "1": found')


MISSING = "The words the page lost"


@pytest.mark.parametrize("pattern", ["zz", "(?<=a+)b"], ids=["control", "unreadable"])
@pytest.mark.parametrize("kind", ["http", "json"])
async def test_every_failed_assertion_is_named(
    monkeypatch: pytest.MonkeyPatch, kind: str, pattern: str
) -> None:
    first = (
        {"on": "body", "op": "contains", "value": MISSING}
        if kind == "http"
        else {"query": "a", "op": "eq", "value": MISSING}
    )
    second = {
        **({"on": "body"} if kind == "http" else {"query": "a"}),
        "op": "matches",
        "value": pattern,
    }
    result = await _run(monkeypatch, kind, b'{"a": "x"}', first, second)
    assert result["success"] is False
    assert "Assertion 2" in result["error"]
    assert "Assertion 1" in result["error"], result["error"]


async def test_a_quote_in_a_title_is_quoted_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server masks a quoted password whole only where it sees its quotes."""
    body = b'<title>password="correct horse"</title>'
    result = await _run(
        monkeypatch, "http", body, {"on": "title", "op": "contains", "value": "a\nb"}
    )

    assert result["error"] == (
        'Assertion 1: the title does not contain "a\\nb": '
        'it is "password="correct horse""'
    )
