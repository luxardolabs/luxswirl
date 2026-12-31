"""A json check judges several things its answer must hold (`assertions`), each a JSONata
query, an operator and a value; and how old a time in the answer is, which catches an
ingest that stalled while every page still loads."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.checks import _json_assertions
from app.checks import json as json_check
from app.checks._answer_query import JsonQuestion, quick_verdict
from app.checks.base import CheckConfigError
from app.checks.json import JSONCheck
from app.shared.check_assertion import parse_assertions
from app.shared.check_error import CheckFailureKind
from test_answer_processes import NAMES, SQUARE, _drained, _longest_pause, _serving

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]

ANSWER = {
    "status": "ok",
    "depth": 12,
    "ratio": 0.5,
    "text": "12.5",
    "up": True,
    "off": False,
    "none": None,
    "empty": "",
    "zero": 0,
    "items": ["a", "b", 3],
    "no_items": [],
    "nested": {"a.b": 1},
    "nothing_in": {},
    "big": 12345678901234567890,
}


def _cfg(*assertions: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": "c",
        "check_type": "json",
        "target": "http://192.0.2.10/",
        "timeout": 20,
        "assertions": list(assertions),
        **fields,
    }


def _entry(query: str, op: str, value: object = None) -> dict[str, Any]:
    return {"query": query, "op": op} | ({} if value is None else {"value": value})


async def _run(
    monkeypatch: pytest.MonkeyPatch, cfg: dict[str, Any], answer: object = None
) -> dict[str, Any]:
    async def send(*_: Any, **__: Any) -> httpx.Response:
        return httpx.Response(200, json=ANSWER if answer is None else answer)

    monkeypatch.setattr(json_check, "ssrf_guarded_send", send)
    return await JSONCheck(cfg).run()


HOLDS = [
    ("status", "eq", "ok"),
    ("depth", "eq", 12),
    ("depth", "eq", "12"),
    ("depth", "eq", "12.0"),
    ("ratio", "eq", 0.5),
    ("text", "eq", "12.5"),
    ("up", "eq", True),
    ("up", "eq", "true"),
    ("off", "eq", "false"),
    ("none", "eq", "null"),
    ("big", "eq", 12345678901234567890),
    ("status", "ne", "down"),
    ("up", "ne", "1"),
    ("none", "ne", "ok"),
    ("none", "exists", None),
    ("off", "exists", None),
    ("no_items", "exists", None),
    ("zero", "not_empty", None),
    ("off", "not_empty", None),
    ("items", "not_empty", None),
    ("depth", "gt", 11.5),
    ("text", "gt", "12"),
    ("depth", "lt", "13"),
    ("depth", "between", [12, 20]),
    ("depth", "between", "1, 12"),
    ("ratio", "between", ["0", "1e0"]),
    ("status", "contains", "o"),
    ("items", "contains", "b"),
    ("items", "contains", 3),
    ("status", "matches", "^o[k]$"),
    ("depth", "matches", r"^\d\d$"),
    ('nested."a.b"', "eq", 1),
    ("$count(items)", "gt", 2),
]


@pytest.mark.parametrize(("query", "op", "value"), HOLDS)
async def test_what_a_query_finds_is_as_asserted(
    monkeypatch: pytest.MonkeyPatch, query: str, op: str, value: object
) -> None:
    result = await _run(monkeypatch, _cfg(_entry(query, op, value)))

    assert result["success"] is True, result.get("error")


FAILS = [
    ("status", "eq", "up", 'status is not "up": found "ok"'),
    ("depth", "eq", "12.1", 'depth is not "12.1": found 12'),
    ("up", "eq", "1", 'up is not "1": found true'),
    ("up", "eq", 1, 'up is not "1": found true'),
    ("zero", "eq", False, 'zero is not "false": found 0'),
    ("items", "eq", "a", 'items is not "a": found a list of 3'),
    ("nested", "eq", "x", 'nested is not "x": found an object of 1'),
    ("big", "eq", "12345678901234567891", None),
    ("status", "ne", "ok", 'status is "ok": found "ok"'),
    ("gone.there", "exists", None, "gone.there is not there: found nothing"),
    ("empty", "not_empty", None, 'empty is empty: found ""'),
    ("none", "not_empty", None, "none is empty: found null"),
    ("no_items", "not_empty", None, "no_items is empty: found a list of 0"),
    ("nothing_in", "not_empty", None, "nothing_in is empty: found an object of 0"),
    ("depth", "gt", 12, "depth is not over 12: found 12"),
    ("depth", "lt", 12, "depth is not under 12: found 12"),
    ("status", "gt", 1, 'status is not over 1: found "ok"'),
    ("up", "gt", 0, "up is not over 0: found true"),
    ("depth", "between", [13, 20], "depth is not between 13 and 20: found 12"),
    ("status", "contains", "x", 'status does not contain "x": found "ok"'),
    ("items", "contains", "3.5", None),
    ("depth", "contains", "1", 'depth does not contain "1": found 12'),
    ("status", "matches", "^k", 'status does not match "^k": found "ok"'),
    ("items", "matches", "a", 'items does not match "a": found a list of 3'),
]


@pytest.mark.parametrize(("query", "op", "value", "said"), FAILS)
async def test_a_failure_names_the_assertion_and_what_was_found(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    op: str,
    value: object,
    said: str | None,
) -> None:
    cfg = _cfg(_entry("status", "eq", "ok"), _entry(query, op, value))
    result = await _run(monkeypatch, cfg)

    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.CONTENT_MISMATCH
    if said is not None:
        assert result["error"] == f"Assertion 2: {said}"


VALUED = ["eq", "ne", "gt", "lt", "contains", "matches"]


@pytest.mark.parametrize(
    ("op", "value"),
    [
        *((op, "1") for op in VALUED),
        ("between", [0, 2]),
        ("age_lt", "1d"),
        ("not_empty", None),
    ],
)
async def test_a_query_that_finds_nothing_holds_nothing(
    monkeypatch: pytest.MonkeyPatch, op: str, value: object
) -> None:
    result = await _run(monkeypatch, _cfg(_entry("misspelt", op, value)))

    assert result["error"].endswith("found nothing")


# What the agent's clock says while an age is judged (`clock`).
NOW = datetime(2026, 12, 30, 12, 0, 45, tzinfo=UTC)
EAST = timezone(timedelta(hours=5, minutes=30))
FRESH = [
    (NOW - timedelta(minutes=5)).isoformat(),
    (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
    (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z"),
    (NOW - timedelta(minutes=5)).astimezone(EAST).isoformat(),
    int(NOW.timestamp()) - 300,
    NOW.timestamp() - 300,
    int(NOW.timestamp() * 1000) - 300_000,
    str(int(NOW.timestamp()) - 300),
    str(int(NOW.timestamp() * 1000) - 300_000),
    # A little ahead: the two clocks differ.
    (NOW + timedelta(minutes=2)).isoformat(),
]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent's clock stands at NOW, however long the suite has run."""
    stands = SimpleNamespace(time=NOW.timestamp)
    monkeypatch.setattr(_json_assertions, "time", stands)


# Named by number: a time in a name says nothing of what it tries.
@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("stamp", FRESH, ids=map(str, range(len(FRESH))))
async def test_a_time_newer_than_the_limit_holds(
    monkeypatch: pytest.MonkeyPatch, stamp: object
) -> None:
    fresh = _cfg(_entry("at", "age_lt", "10m"))
    assert (await _run(monkeypatch, fresh, {"at": stamp}))["success"] is True


STALE = [
    (
        (NOW - timedelta(hours=3, minutes=12, seconds=5)).isoformat(),
        "3 h 12 min old",
    ),
    ((NOW - timedelta(days=150, minutes=1)).isoformat(), "150 d old"),
    (NOW.strftime("%Y%m%d"), None),
    (
        (NOW + timedelta(hours=2, seconds=30)).isoformat(),
        "ahead of the agent's clock",
    ),
    ("yesterday", "which is no time it can read"),
    (int(NOW.timestamp() * 1e6), "which is no time it can read"),
    ([NOW.isoformat()] * 2, "found a list of 2, which is no time it can read"),
    (True, "found true, which is no time it can read"),
    ("9999-12-31T23:59:59-23:00", "ahead of the agent's clock"),
]


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize(("stamp", "said"), STALE, ids=map(str, range(len(STALE))))
async def test_a_time_that_is_old_or_none_fails_saying_so(
    monkeypatch: pytest.MonkeyPatch, stamp: object, said: str | None
) -> None:
    limit = "1s" if said is None else "10m"
    result = await _run(monkeypatch, _cfg(_entry("at", "age_lt", limit)), {"at": stamp})

    assert result["success"] is False
    assert result["error"].startswith(f"Assertion 1: at is not under {limit} old: ")
    assert (said or "old") in result["error"]


async def test_the_single_query_works_as_it_did_and_beside_a_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    single = {"json_path": "status", "expected_value": "up"}
    alone = _cfg(**single)
    del alone["assertions"]
    result = await _run(monkeypatch, alone)
    assert result["error"] == "Value 'ok' does not equal expected 'up'"

    both = await _run(monkeypatch, _cfg(_entry("depth", "gt", 20), **single))
    assert both["error"].split("; ") == [
        "Value 'ok' does not equal expected 'up'",
        "Assertion 1: depth is not over 20: found 12",
    ]
    with pytest.raises(CheckConfigError):
        JSONCheck(_cfg(_entry("depth", "gt", 20), json_path="status"))


FRESHNESS = "$millis() - $toMillis(updated_at) < 600000"


@pytest.mark.parametrize(("minutes", "passes"), [(5, True), (15, False)])
async def test_the_documented_expression_judges_how_old_a_time_is(
    monkeypatch: pytest.MonkeyPatch, minutes: int, passes: bool
) -> None:
    """docs/user-guide/checks.md, "How old the data is"."""
    stamp = datetime.now(UTC) - timedelta(minutes=minutes)
    cfg = _cfg(json_path=FRESHNESS, expected_value="true")
    del cfg["assertions"]
    result = await _run(monkeypatch, cfg, {"updated_at": stamp.isoformat()})

    assert result["success"] is passes


async def test_a_query_that_cannot_be_asked_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _run(
        monkeypatch, _cfg(_entry("a[", "eq", "1"), _entry("status", "eq", "ok"))
    )

    assert result["error"].startswith("Assertion 1: a[ cannot be asked: ")
    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE


async def test_what_is_quoted_of_a_value_is_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = {"v": "s3cret\n" * 5000, "l": ["s3cret"] * 50, "n": 10**400}
    result = await _run(
        monkeypatch,
        _cfg(*(_entry(f"{q}{' ' * 300}", "eq", "x") for q in "vln")),
        answer,
    )

    long, listed, number = result["error"].split("; ")
    assert len(long) < 320 and "\n" not in long
    assert listed.endswith("found a list of 50")
    assert number.endswith("found a number of over 300 digits")


BAD = [
    {"query": "", "op": "exists"},
    {"query": "a" * 501, "op": "exists"},
    {"query": 1, "op": "exists"},
    {"query": "a", "op": "is", "value": "1"},
    {"query": "a", "op": "eq"},
    {"query": "a", "op": "eq", "value": ""},
    {"query": "a", "op": "eq", "value": [1]},
    {"query": "a", "op": "exists", "value": "1"},
    {"query": "a", "op": "gt", "value": "many"},
    {"query": "a", "op": "gt", "value": True},
    {"query": "a", "op": "gt", "value": float("nan")},
    {"query": "a", "op": "gt", "value": "1e999"},
    {"query": "a", "op": "eq", "value": 10**5000},
    {"query": "a", "op": "between", "value": 1},
    {"query": "a", "op": "between", "value": [2, 1]},
    {"query": "a", "op": "between", "value": [1, 2, 3]},
    {"query": "a", "op": "age_lt", "value": "10"},
    {"query": "a", "op": "age_lt", "value": "0m"},
    {"query": "a", "op": "age_lt", "value": 600},
    {"query": "a", "op": "matches", "value": "("},
    {"on": "body", "op": "contains", "value": "x"},
]


@pytest.mark.parametrize("bad", BAD)
def test_what_nothing_can_judge_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(CheckConfigError):
        JSONCheck(_cfg(bad))


def test_an_entry_parsed_twice_is_the_same() -> None:
    """The server stores what it parsed, and the agent parses that again."""
    given = [
        _entry(query, op, value) for query, op, value in HOLDS if value is not None
    ][:20]
    once = parse_assertions(given)

    assert parse_assertions(json.loads(json.dumps(once))) == once


# --- The whole list is bounded, not each entry alone ---


async def _served(body: bytes, *entries: dict[str, Any], timeout: float) -> Any:
    async with _serving(body) as port:
        cfg = _cfg(*entries, target=f"http://127.0.0.1:{port}/", timeout=timeout)

        async def run() -> dict[str, Any] | str:
            try:
                return await JSONCheck(cfg).run()
            except TimeoutError:
                return "timeout"

        begun = time.monotonic()
        pause, result = await _longest_pause(run())
        return pause, result, time.monotonic() - begun


async def test_a_list_of_costly_queries_ends_at_the_checks_timeout() -> None:
    pause, result, took = await _served(
        NAMES, *[_entry(SQUARE, "gt", 0)] * 20, timeout=1.5
    )

    assert result == "timeout"
    assert took < 6
    assert pause < 0.3
    assert await _drained() == []


async def test_a_list_of_runaway_patterns_ends_at_the_checks_timeout() -> None:
    body = json.dumps({"v": "a" * 40 + "b"}).encode()
    pause, result, took = await _served(
        body, *[_entry("v", "matches", "^(a+)+$")] * 20, timeout=1.5
    )

    assert result == "timeout"
    assert took < 6
    assert pause < 0.3
    assert await _drained() == []


def test_a_list_is_answered_in_the_agent_only_within_one_querys_bound() -> None:
    """Twenty queries, each bounded alone, are twenty times the wait."""
    content = json.dumps({"v": ["x"] * 5000}).encode()

    def quick(count: int, query: str, op: str, value: str) -> bool:
        entries = [_entry(query, op, value)] * count
        return (
            quick_verdict(content, JsonQuestion(None, None, "", 5.0, entries))
            is not None
        )

    assert quick(1, "$count(v)", "gt", "1")
    assert not quick(20, "$count(v)", "gt", "1")
    assert quick(1, "$count(v)", "matches", "a{4}") is False
