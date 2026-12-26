"""Each report says which of its results could not be sent when they were due.

The server tells no outage that was over when it arrived, and only the agent knows
which results it held back: all it reads back from its disk, and in its first live
report after a cut those from before the server was reached again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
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


def _batch() -> list[dict[str, Any]]:
    stamp = datetime.now(UTC).isoformat()
    return [{"check_id": "c1", "timestamp": stamp, "success": True}]


async def _replay(reporter: Reporter) -> None:
    pending = await reporter._in_storage(reporter._process_stored_reports_sync)
    await reporter._replay_pending(pending)


async def test_a_report_in_time_names_none(tmp_path: Path) -> None:
    server = _Server()
    reporter = await _reporter(tmp_path, server)
    assert await reporter.send_batch(_batch())
    assert [body["late_through"] for body in server.got] == [None]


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
    assert replayed["late_through"] == replayed["timestamp"]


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
    assert all(body["late_through"] == body["timestamp"] for body in parts)
