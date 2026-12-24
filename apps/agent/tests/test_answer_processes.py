"""A question of an answer that could take long (a costly query, a pattern with a
repeat, a large document) runs in a process that ends with its check: no other task,
no later check and no stop of the agent waits on it."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.checks import _answer_process
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.check_error import CheckFailureKind

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]

# $distinct takes the square of its input's length.
SQUARE = "$count($distinct($))"
NAMES = json.dumps([f"host-name-{n:08d}" for n in range(40_000)]).encode()
OBJECTS = b"[" + b'{"a":1},' * 1_500_000 + b"{}]"
HEALTHY = json.dumps(["x" * 100] * 1000).encode()


def _cfg(port: int, **fields: Any) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": "c",
        "check_type": "json",
        "target": f"http://127.0.0.1:{port}/",
        "timeout": 20,
        "json_path": "$count($)",
        "expected_value": 1,
        **fields,
    }


@asynccontextmanager
async def _serving(body: bytes) -> AsyncIterator[int]:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            await r.readuntil(b"\r\n\r\n")
            w.write(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await w.drain()
        except ConnectionError:
            pass
        finally:
            w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


async def _run(
    cfg: dict[str, Any], check: type[HTTPCheck | JSONCheck] = JSONCheck
) -> dict[str, Any] | str:
    """As the executor runs it."""
    try:
        return await asyncio.wait_for(check(cfg).run(), cfg["timeout"])
    except TimeoutError:
        return "timeout"


async def _longest_pause(run: Awaitable[Any]) -> tuple[float, Any]:
    """How long the event loop's other tasks waited for a turn while `run` ran,
    and its result."""
    longest = 0.0

    async def turns() -> None:
        nonlocal longest
        while True:
            asked = time.monotonic()
            await asyncio.sleep(0)
            longest = max(longest, time.monotonic() - asked)

    other = asyncio.create_task(turns())
    try:
        result = await run
        return longest, result
    finally:
        other.cancel()


def _children() -> list[int]:
    """This process's children that read answers, a dead one not reaped included."""
    found = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            state = stat.read_text().rpartition(")")[2].split()
            asked = (stat.parent / "cmdline").read_bytes()
        except OSError:
            continue
        if int(state[1]) == os.getpid() and (state[0] == "Z" or b"_answer" in asked):
            found.append(int(stat.parent.name))
    return found


async def _child() -> int:
    """The one child, once it runs."""
    while not (running := _children()):
        await asyncio.sleep(0.01)
    return running[0]


async def _drained() -> list[int]:
    """The children left once those ending have had a moment to."""
    until = time.monotonic() + 1
    while (left := _children()) and time.monotonic() < until:
        await asyncio.sleep(0.02)
    return left


COSTLY = {
    "one long builtin": (NAMES, SQUARE),
    "the second item of an array": (OBJECTS, "[1, $count($[a=2])]"),
    "the second key of an object": (OBJECTS, '{"n": 1, "bad": $count($[a=2])}'),
}


@pytest.mark.parametrize("name", COSTLY)
async def test_checks_still_run_after_queries_that_outlast_their_timeout(
    name: str,
) -> None:
    body, query = COSTLY[name]
    async with _serving(HEALTHY) as good, _serving(body) as bad:
        for _ in range(4):
            await _run(_cfg(bad, json_path=query, timeout=0.6))
        left = await _drained()
        begun = time.monotonic()
        after = await _run(_cfg(good, expected_value=1000, timeout=5))

    assert left == []
    assert isinstance(after, dict) and after["success"] is True, after
    assert time.monotonic() - begun < 3


async def test_a_process_that_answered_is_kept_until_the_agent_stops() -> None:
    async with _serving(HEALTHY) as port:
        await _run(_cfg(port, expected_value=1000))
        first = _children()
        await _run(_cfg(port, expected_value=1000))
        again = _children()
    await _answer_process.aclose_all()

    assert len(first) == 1
    assert again == first
    assert _children() == []


async def test_a_cancelled_check_leaves_no_process() -> None:
    async with _serving(NAMES) as port:
        run = asyncio.create_task(JSONCheck(_cfg(port, json_path=SQUARE)).run())
        async with asyncio.timeout(10):
            child = await _child()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

        assert child not in _children()


STOPPING = """
import asyncio
from app.checks.json import JSONCheck

async def main():
    async def handle(r, w):
        await r.readuntil(b"\\r\\n\\r\\n")
        body = b"[" + b",".join(b'"host-%d"' % n for n in range(100_000)) + b"]"
        w.write(b"HTTP/1.1 200 OK\\r\\nContent-Length: %d\\r\\n\\r\\n" % len(body) + body)
        await w.drain()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    run = asyncio.create_task(JSONCheck({
        "check_id": "c", "name": "c", "check_type": "json", "timeout": 60,
        "target": "http://127.0.0.1:%d/" % server.sockets[0].getsockname()[1],
        "json_path": "$count($distinct($))", "expected_value": 1,
    }).run())
    await asyncio.sleep(1.5)
    assert not run.done()

asyncio.run(main())
"""


def test_the_agent_stops_while_a_query_runs() -> None:
    begun = time.monotonic()
    subprocess.run([sys.executable, "-c", STOPPING], timeout=15, check=True)

    assert time.monotonic() - begun < 10


SMALL = json.dumps([f"{n:x}" for n in range(8_000)]).encode()
LONG_WORD = json.dumps({"v": "a" * 40 + "b"}).encode()
HOLDING_UP = {
    "a builtin that takes the square": (SMALL, {"json_path": SQUARE}),
    "a query that loops by itself": (
        b"{}",
        {"json_path": "$count($map([1..300000], function($v){$v*2}))"},
    ),
    "a query for the whole document at every item": (
        SMALL,
        {"json_path": "$count($[$count($$) = 1])"},
    ),
    "a pattern that tries every split": (
        LONG_WORD,
        {"json_path": "v", "comparison_type": "regex", "expected_value": "^(a+)+$"},
    ),
    "a large document": (b"[" + b'{"":[]},' * 3_700_000 + b"{}]", {}),
}


@pytest.mark.parametrize("name", HOLDING_UP)
async def test_no_query_holds_up_the_agents_other_tasks(name: str) -> None:
    body, fields = HOLDING_UP[name]
    async with _serving(body) as port:
        pause, _ = await _longest_pause(_run(_cfg(port, timeout=3, **fields)))

    # About 0.03 s on an idle machine.
    assert pause < 0.3


async def test_no_content_pattern_holds_up_the_agents_other_tasks() -> None:
    async with _serving(b"status " * 60_000) as port:
        pause, _ = await _longest_pause(
            _run(
                _cfg(port, check_type="http", content_regex="status.*ok", timeout=2),
                HTTPCheck,
            )
        )

    assert pause < 0.3
    assert await _drained() == []


async def test_a_waiting_check_is_held_to_its_own_timeout() -> None:
    """Few run at once; the others wait, and end at their own timeouts."""
    async with _serving(NAMES) as port:
        runs = asyncio.gather(
            *(_run(_cfg(port, json_path=SQUARE, timeout=3)) for _ in range(12))
        )
        most = 0
        begun = time.monotonic()
        while not runs.done():
            most = max(most, len(_children()))
            await asyncio.sleep(0.02)
        took = time.monotonic() - begun

    assert await runs == ["timeout"] * 12
    assert 1 <= most <= 4
    assert took < 5


async def test_one_targets_slow_answers_leave_room_for_the_others() -> None:
    """A target holds two of the four at most, however many checks ask it."""
    async with _serving(NAMES) as bad, _serving(HEALTHY) as good:
        slow = [
            asyncio.create_task(_run(_cfg(bad, json_path=SQUARE, timeout=60)))
            for _ in range(6)
        ]
        async with asyncio.timeout(20):
            while len(_children()) < 2:
                await asyncio.sleep(0.02)
        healthy = _cfg(good, expected_value=1000)
        healthy["target"] = f"http://localhost:{good}/"
        result = await _run(healthy)
        held = len(_children())
        still = [each.done() for each in slow]
        for each in slow:
            each.cancel()
        await asyncio.gather(*slow, return_exceptions=True)

    assert isinstance(result, dict) and result["success"] is True, result
    # The two, and the one kept that answered the other target.
    assert held == 3
    assert still == [False] * 6


async def test_closing_while_a_query_runs_leaves_its_answer_and_no_process() -> None:
    """The agent closes the processes as it stops: a check still running gets its
    answer, one asked after it too, and neither leaves its process behind."""
    looping = "$count($map([1..100000], function($v){$v*2}))"
    async with _serving(b"{}") as port:
        cfg = _cfg(port, json_path=looping, expected_value=100_000, timeout=60)
        run = asyncio.create_task(_run(cfg))
        async with asyncio.timeout(20):
            await _child()
        await _answer_process.aclose_all()
        assert not run.done()
        during = await run
        left = await _drained()
        after = await _run(cfg)

    for result in (during, after):
        assert isinstance(result, dict) and result["success"] is True, result
    assert left == []
    assert await _drained() == []


async def test_a_process_that_is_killed_is_the_checks_failure() -> None:
    async with _serving(NAMES) as port:
        run = asyncio.create_task(_run(_cfg(port, json_path=SQUARE)))
        async with asyncio.timeout(10):
            os.kill(await _child(), signal.SIGKILL)
        result = await run

    assert isinstance(result, dict)
    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE
    assert "the process reading it ended (exit code -9)" in result["error"]


async def test_a_query_past_the_memory_limit_is_the_checks_failure() -> None:
    async with _serving(b'{"a": "x"}') as port:
        result = await _run(_cfg(port, json_path="$length($pad(a, 2000000000))"))
        after = await _run(_cfg(port, json_path="$pad(a, 3)", expected_value="x  "))

    assert isinstance(result, dict) and isinstance(after, dict)
    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE
    assert "takes over 1024 MiB of memory" in result["error"]
    assert after["success"] is True, after


async def test_the_process_is_given_nothing_of_the_agents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LUXSWIRL_AUTH_KEY", "a-registration-key")
    async with _serving(NAMES) as port:
        cfg = _cfg(port, json_path=SQUARE, headers={"Authorization": "a-header"})
        run = asyncio.create_task(JSONCheck(cfg).run())
        async with asyncio.timeout(10):
            process = Path("/proc") / str(await _child())
            while b"_answer" not in (process / "cmdline").read_bytes():
                await asyncio.sleep(0.01)
        environment = (process / "environ").read_bytes()
        command = (process / "cmdline").read_bytes()
        files = {int(each.name) for each in (process / "fd").iterdir()}
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    assert environment == b""
    assert b"a-header" not in command and b"distinct" not in command
    assert files <= {0, 1, 2, 3}


def _rows() -> Iterator[dict[str, Any]]:
    return ({"n": n, "s": "on" if n % 3 else "off", "z": None} for n in range(300))


# Each asked of a small document (read in the agent) and of the same one with a
# member that makes it large (read in a process).
SAME = [
    ("p[s='on'].n", [1], "equals"),
    ("$sum(p.n)", "44850", "equals"),
    ("$sum(p.n)", "1", "greater_than"),
    ("p[0]", {}, "equals"),
    ("p[0].s", "of", "contains"),
    ("p[0].s", "^o", "regex"),
    ("p[0].s", "[", "regex"),
    ("p[0].s", "off", "like"),
    ("p[0].z", "x", "equals"),
    ("p.z", "x", "not_equals"),
    ("nope", "x", "equals"),
    ("p[", "x", "equals"),
    ("$sum(p.s)", "x", "equals"),
    ("p[1].n = 1", "true", "equals"),
    ("snow", "\u2603", "equals"),
    ("snow", "no", "equals"),
    ("half", "no", "equals"),
]


@pytest.mark.parametrize(("path", "expected", "comparison"), SAME)
async def test_a_process_answers_as_the_agent_does(
    path: str, expected: Any, comparison: str
) -> None:
    document = {"p": list(_rows()), "snow": "\u2603", "half": "\ud800"}
    results = []
    for extra in ({}, {"large": "x" * 100_000}):
        async with _serving(json.dumps({**document, **extra}).encode()) as port:
            result = await _run(
                _cfg(
                    port,
                    json_path=path,
                    expected_value=expected,
                    comparison_type=comparison,
                )
            )
        assert isinstance(result, dict)
        for field in ("latency_ms", "check_id", "target"):
            del result[field]
        results.append(result)

    assert results[0] == results[1]


async def test_an_answer_that_is_not_json_reads_the_same_at_any_size() -> None:
    errors = []
    for body in (b"<html>", b"<html>" * 20_000):
        async with _serving(body) as port:
            result = await _run(_cfg(port))
        assert isinstance(result, dict)
        assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE
        errors.append(result["error"])

    assert errors[0] == errors[1]
    assert errors[0].startswith("Failed to parse response as JSON: Expecting value")


@pytest.mark.parametrize("size", [0, 100_000])
async def test_a_pattern_no_search_can_hold_is_the_checks_configuration(
    size: int,
) -> None:
    async with _serving(b"a" * size) as port:
        result = await HTTPCheck(
            _cfg(port, check_type="http", content_regex="a{4294967296}")
        ).run()

    assert result["error_kind"] == CheckFailureKind.INVALID_CONFIG


@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        pytest.param(b"1" * 9_900_000, r"\d\d\d\d-\d\d-\d\d", id="a large text"),
        pytest.param(b"a" * 60_000, "a" * 499 + "b", id="a long pattern"),
    ],
)
async def test_a_pattern_costly_for_its_text_is_searched_in_a_process(
    body: bytes, pattern: str
) -> None:
    async with _serving(body) as port:
        result = await _run(
            _cfg(port, check_type="http", content_regex=pattern), HTTPCheck
        )
        used = _children()

    assert isinstance(result, dict)
    assert result["error_kind"] == CheckFailureKind.CONTENT_MISMATCH
    assert len(used) == 1


async def test_a_content_pattern_is_searched_in_an_answer_of_any_size() -> None:
    for padding in (b"", b" " * 100_000):
        async with _serving(padding + "status: \u2603 ok".encode()) as port:
            cfg = _cfg(port, check_type="http")
            found = await HTTPCheck({**cfg, "content_regex": "status.*ok"}).run()
            missed = await HTTPCheck({**cfg, "content_regex": "status.*down"}).run()
            broken = await HTTPCheck({**cfg, "content_regex": "status.*("}).run()

        assert found["success"] is True, found
        assert missed["error"] == "Content does not match regex: status.*down"
        assert missed["error_kind"] == CheckFailureKind.CONTENT_MISMATCH
        assert broken["error_kind"] == CheckFailureKind.INVALID_CONFIG
