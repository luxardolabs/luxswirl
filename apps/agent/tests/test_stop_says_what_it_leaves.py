"""What the server last heard of a stopped agent's disk is what is on it.

The stop is said first, so another agent takes its checks over at once. Results the stop
then stores, or a replay that ends during it, change what is there: it is said again.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agent import http_client
from app.agent.lifecycle import LifecycleManager
from test_clean_stop_last_word import RUN, _reporter, _sender

pytestmark = pytest.mark.unit


class _Loop:
    def stop(self) -> None: ...


class _Jobs:
    async def stop(self) -> None: ...


def _on_disk(path: Path) -> int:
    conn = sqlite3.connect(str(path / "pending_reports.db"))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM pending_batches").fetchone()[0])
    finally:
        conn.close()


async def _stop_whole(
    tmp_path: Path,
    *,
    pending: int,
    report: Any,
    held: int,
    replaying: bool = False,
    before: asyncio.Event | None = None,
) -> tuple[dict[str, Any], int, float]:
    said: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        said.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {}})

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server)
    )
    reporter = await _reporter(tmp_path, pending=pending)
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(report))
    if replaying:
        reporter.running = True
        reporter.stored_reports_task = asyncio.create_task(
            reporter.process_stored_reports()
        )
        assert before is not None
        await asyncio.wait_for(before.wait(), 5)
    reporter.running = True
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    for number in range(held):
        queue.put_nowait(
            {
                "check_id": f"c{number}",
                "success": True,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
    sender = _sender(reporter)
    lifecycle = LifecycleManager(
        config={},
        metrics={},
        result_queue=queue,
        reporter=reporter,
        job_processor=_Jobs(),
        heartbeat_sender=sender,
        result_processor=_Loop(),
        health_monitor=_Loop(),
        run_id=RUN,
    )
    lifecycle.running = True
    started = time.monotonic()
    try:
        await lifecycle.shutdown()
    finally:
        await http_client.aclose_all()
    return said[-1], _on_disk(tmp_path), time.monotonic() - started


async def test_control_a_stop_with_nothing_held_says_what_it_leaves(
    tmp_path: Path,
) -> None:
    said, left, _ = await _stop_whole(
        tmp_path, pending=2, held=0, report=lambda r: httpx.Response(503)
    )
    assert left == 2 and said["stored_reports_count"] == left


async def test_control_results_taken_at_the_stop(tmp_path: Path) -> None:
    said, left, _ = await _stop_whole(
        tmp_path, pending=0, held=3, report=lambda r: httpx.Response(200, json={})
    )
    assert left == 0 and said["stored_reports_count"] == left


@pytest.mark.parametrize("status", [413, 503])
async def test_results_the_stop_itself_stores_are_in_what_it_says(
    tmp_path: Path, status: int
) -> None:
    """The server answers heartbeats, and its reports route (or a proxy) refuses."""
    said, left, _ = await _stop_whole(
        tmp_path, pending=0, held=3, report=lambda r: httpx.Response(status)
    )
    assert left == 1
    assert said["stored_reports_count"] == left


async def test_a_replay_that_ends_during_the_stop(tmp_path: Path) -> None:
    """An agent draining its backlog is restarted or stopped."""
    asked = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        asked.set()
        await asyncio.sleep(0.5)
        return httpx.Response(200, json={})

    said, left, _ = await _stop_whole(
        tmp_path, pending=2, held=0, report=slow, replaying=True, before=asked
    )
    assert left == 0
    assert said["stored_reports_count"] == left


async def test_the_worst_stop_has_its_results_on_disk_within_dockers_ten_seconds(
    tmp_path: Path,
) -> None:
    """The server hangs, the heartbeat loop is measuring, the store is slow to read."""

    async def hangs(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3)
        raise httpx.ReadTimeout("hung")

    http_client._server_client = httpx.AsyncClient(transport=httpx.MockTransport(hangs))
    reporter = await _reporter(tmp_path)
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(hangs))
    reporter.running = True
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    queue.put_nowait(
        {"check_id": "c", "success": True, "timestamp": datetime.now(UTC).isoformat()}
    )
    sender = _sender(reporter)
    lifecycle = LifecycleManager(
        config={},
        metrics={},
        result_queue=queue,
        reporter=reporter,
        job_processor=_Jobs(),
        heartbeat_sender=sender,
        result_processor=_Loop(),
        health_monitor=_Loop(),
        run_id=RUN,
    )
    lifecycle.running = True
    lifecycle.heartbeat_task = asyncio.create_task(asyncio.sleep(60))
    held = asyncio.create_task(asyncio.to_thread(reporter._storage.run, time.sleep, 2))
    await asyncio.sleep(0.1)
    started = time.monotonic()
    stop = asyncio.create_task(lifecycle.shutdown())
    while not _on_disk(tmp_path):
        assert time.monotonic() - started < 10
        await asyncio.sleep(0.1)
    await stop
    await held
    await http_client.aclose_all()
