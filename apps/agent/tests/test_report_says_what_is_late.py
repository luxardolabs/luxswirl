"""Each report says which of its results could not be sent when they were due.

The server tells no outage that was over when it arrived, and only the agent knows
which results it held back: all it reads back from its disk, and in its first live
report after a cut those from before the server was reached again. It says too whether
more is to follow, so the server judges a backlog once it has it whole.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agent import reporter as module
from app.agent.reporter import Reporter

pytestmark = pytest.mark.unit


class _Server:
    """Answers each report by the next of `answers`, and 200 after them."""

    def __init__(self, *answers: int) -> None:
        self.answers = list(answers)
        self.got: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.got.append(json.loads(request.content))
        status = self.answers.pop(0) if self.answers else 200
        if status == 0:
            raise httpx.ConnectError("no route")
        return httpx.Response(status, text="")


async def _reporter(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]
) -> Reporter:
    reporter = Reporter(
        {
            "agent_id": "a1",
            "server_url": "https://server.example",
            "auth_key": "k1",
            "report_storage_path": str(tmp_path),
            "report_max_retries": 2,
            "report_retry_delay": 0,
        }
    )
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reporter.running = True
    await reporter._init_storage()
    return reporter


def _batch(at: datetime | None = None) -> list[dict[str, Any]]:
    stamp = (at or datetime.now(UTC)).isoformat()
    return [{"check_id": "c1", "timestamp": stamp, "success": True}]


async def _replay(reporter: Reporter) -> None:
    pending = await reporter._in_storage(reporter._process_stored_reports_sync)
    await reporter._replay_pending(pending)


async def test_a_report_in_time_names_none(tmp_path: Path) -> None:
    server = _Server()
    reporter = await _reporter(tmp_path, server)
    assert await reporter.send_batch(_batch())
    assert [body["late_through"] for body in server.got] == [None]
    assert server.got[0]["report_interval"] == reporter.report_interval


@pytest.mark.parametrize("failure", [0, 503])
async def test_a_retry_that_works_is_no_cut(tmp_path: Path, failure: int) -> None:
    server = _Server(failure)
    reporter = await _reporter(tmp_path, server)
    assert await reporter.send_batch(_batch())
    assert [body["late_through"] for body in server.got] == [None, None]


async def test_what_was_stored_is_late_whole(tmp_path: Path) -> None:
    server = _Server(0, 0)
    reporter = await _reporter(tmp_path, server)
    batch = _batch()
    assert not await reporter.send_batch(batch)
    await _replay(reporter)

    replayed = server.got[-1]
    assert replayed["checks"] == batch
    # Said outright: a clock set right since may leave its stamps in the future.
    assert (replayed["stored"], replayed["late_through"]) == (True, None)


@pytest.mark.parametrize("failure", [0, 503])
async def test_the_first_live_report_after_a_cut_says_until_when_it_lasted(
    tmp_path: Path, failure: int
) -> None:
    """Its own first try fails too: what waited until then is late, and what ran
    after is in time."""
    server = _Server(failure, failure, failure)
    reporter = await _reporter(tmp_path, server)
    assert not await reporter.send_batch(_batch())
    during = _batch()
    assert await reporter.send_batch(during)
    after = _batch()
    assert await reporter.send_batch(after)

    first, later = server.got[-2:]
    assert not first["stored"] and not later["stored"]
    assert first["checks"] == during
    assert during[0]["timestamp"] <= first["late_through"] <= first["timestamp"]
    # It goes on naming that moment: a slow run from before it reports after.
    assert later["late_through"] == first["late_through"]
    assert after[0]["timestamp"] > later["late_through"]


async def test_a_stored_batch_that_fails_again_says_nothing_of_the_live_ones(
    tmp_path: Path,
) -> None:
    server = _Server(0, 0, 200, 503, 503)
    reporter = await _reporter(tmp_path, server)
    assert not await reporter.send_batch(_batch())
    assert await reporter.send_batch(_batch())
    cut = server.got[-1]["late_through"]
    await _replay(reporter)
    assert await reporter.send_batch(_batch())
    assert server.got[-1]["late_through"] == cut


async def test_a_stored_batch_sent_in_parts_is_late_in_each(tmp_path: Path) -> None:
    server = _Server(0, 0, 413, 413)
    reporter = await _reporter(tmp_path, server)
    assert not await reporter.send_batch(_batch() + _batch())
    await _replay(reporter)
    parts = [body for body in server.got if len(body["checks"]) == 1]
    assert len(parts) == 2
    assert all(body["stored"] for body in parts)


async def _store(reporter: Reporter, count: int) -> None:
    for _ in range(count):
        await reporter._in_storage(reporter._store_batch_to_db_sync, _batch())


async def test_each_report_says_whether_more_is_to_follow(tmp_path: Path) -> None:
    server = _Server()
    reporter = await _reporter(tmp_path, server)
    reporter.batch_size = 2
    await reporter.send_batch(_batch())
    await _store(reporter, 4)
    await reporter.send_batch(_batch())
    await _replay(reporter)
    await reporter.send_batch(_batch())

    said = [(body["stored"], body["stored_left"]) for body in server.got]
    assert said == [
        (False, False),
        (False, True),
        (True, True),
        (True, False),
        (False, False),
    ]


async def test_a_backlog_that_does_not_go_is_not_waited_for(tmp_path: Path) -> None:
    """The live reports go and the stored ones do not: the server would wait for
    what does not come. After the next cut it is waited for again."""
    server = _Server(200, 503, 503, 200, 0, 0, 200, 200)
    reporter = await _reporter(tmp_path, server)
    await _store(reporter, 1)
    await reporter.send_batch(_batch())
    pending = await reporter._in_storage(reporter._process_stored_reports_sync)
    reporter._replay_stuck = not await reporter._replay_pending(pending)
    await reporter.send_batch(_batch())
    assert [server.got[0]["stored_left"], server.got[3]["stored_left"]] == [True, False]

    await reporter.send_batch(_batch())
    await reporter.send_batch(_batch())
    await reporter.send_batch(_batch())
    assert [body["stored_left"] for body in server.got[-2:]] == [True, True]


async def test_a_result_a_size_limit_holds_is_not_waited_for(tmp_path: Path) -> None:
    server = _Server(413)
    reporter = await _reporter(tmp_path, server)
    await _store(reporter, 1)
    await _replay(reporter)
    await reporter.send_batch(_batch())
    assert server.got[-1]["stored_left"] is False


async def test_a_backlog_goes_without_a_pause(tmp_path: Path) -> None:
    """Three hours cut off are some 675 batches: read five at a time, ten seconds
    apart, they took over twenty minutes."""
    server = _Server()
    reporter = await _reporter(tmp_path, server)
    await _store(reporter, 40)
    task = asyncio.create_task(reporter.process_stored_reports())
    try:
        async with asyncio.timeout(8):
            while not server.got or server.got[-1]["stored_left"]:
                await asyncio.sleep(0.05)
    finally:
        reporter.running = False
        await asyncio.wait({task}, timeout=5)
    assert sum(len(body["checks"]) for body in server.got) == 40


async def _recorded(
    tmp_path: Path, answer: Callable[[], int]
) -> tuple[Reporter, list[dict[str, Any]]]:
    """A reporter, and what it sent, each report answered by `answer` (0: no route)."""
    got: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        got.append(json.loads(request.content))
        if not (status := answer()):
            raise httpx.ConnectError("no route")
        return httpx.Response(status, text="")

    return await _reporter(tmp_path, handler), got


@pytest.mark.parametrize("ahead", [0, 30], ids=["control", "clock-was-ahead"])
async def test_the_end_of_the_cut_is_never_in_the_future(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ahead: int
) -> None:
    shift = [timedelta(minutes=ahead)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) + shift[0]

    monkeypatch.setattr(module, "datetime", Clock)
    up = [False]
    reporter, got = await _recorded(tmp_path, lambda: 200 if up[0] else 0)
    await reporter.send_batch(_batch(module.datetime.now(UTC)))
    up[0], shift[0] = True, timedelta(0)  # the link is back, and NTP with it
    await reporter.send_batch(_batch(module.datetime.now(UTC)))
    await reporter.send_batch(_batch(module.datetime.now(UTC)))
    last = got[-1]
    # None, once the clock was set right: it would name every result from then on.
    cut = last["late_through"] or ""
    assert bool(cut) is not bool(ahead)
    assert cut <= last["timestamp"] and last["checks"][0]["timestamp"] > cut


@pytest.mark.parametrize("full", [False, True], ids=["control", "disk-full"])
async def test_a_batch_that_cannot_be_removed_is_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    """The disk is full: each stored batch is taken by the server and stays on the
    disk. The live reports must not say for ever that more is to follow."""
    reporter, got = await _recorded(tmp_path, lambda: 200)
    for _ in range(7):
        await reporter._in_storage(
            reporter._store_batch_to_db_sync, _batch(module.datetime.now(UTC))
        )

    def fails(row_id: int) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    if full:
        monkeypatch.setattr(reporter, "_delete_stored_batch_sync", fails)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(module.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))
    task = asyncio.create_task(reporter.process_stored_reports())
    async with asyncio.timeout(15):
        while not reporter._replay_stuck and await reporter._stored_left(frozenset()):
            await real_sleep(0.02)
    assert reporter._replay_stuck is full
    await reporter.send_batch(_batch(module.datetime.now(UTC)))
    live = (
        got[-1]
        if not got[-1]["stored"]
        else next(b for b in reversed(got) if not b["stored"])
    )
    reporter.running = False
    await asyncio.wait({task}, timeout=5)
    assert live["stored_left"] is False
