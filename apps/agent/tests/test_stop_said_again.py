"""A stop is said again when the server did not say it took the first, or what is on
disk has changed since, within the time a stop has with every loop an agent runs."""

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
from app.agent.health import HealthMonitor
from app.agent.lifecycle import LifecycleManager
from app.shared.config import DEFAULT_AGENT_CONFIG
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


async def _stop(
    tmp_path: Path,
    *,
    watchdog: bool,
    answers: list[tuple[float, int]],
    reports: int = 503,
) -> tuple[list[dict[str, Any]], int, float]:
    """One stop holding one result. `answers`: each heartbeat's (seconds, status), the
    last repeated. The server takes a heartbeat however late its answer is."""
    taken: list[dict[str, Any]] = []
    asked = 0

    async def server(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        seconds, status = answers[min(asked, len(answers) - 1)]
        asked += 1
        if status == 200:
            taken.append(json.loads(request.content))
        allowed = request.extensions["timeout"]["read"]
        await asyncio.sleep(min(seconds, allowed))
        if seconds > allowed:
            raise httpx.ReadTimeout("late", request=request)
        return httpx.Response(status, json={"data": {}})

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server)
    )
    reporter = await _reporter(tmp_path)
    await reporter.start()
    assert reporter.client is not None
    await reporter.client.aclose()
    reporter.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(reports, json={}))
    )
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    queue.put_nowait(
        {"check_id": "c", "success": True, "timestamp": datetime.now(UTC).isoformat()}
    )
    sender = _sender(reporter)
    monitor: Any = _Loop()
    if watchdog:
        monitor = HealthMonitor(
            config={},
            metrics=sender.metrics,
            reporter=reporter,
            result_queue=queue,
            checks=[],
            watchdog_interval=DEFAULT_AGENT_CONFIG["watchdog_interval"],
            watchdog_stall_threshold=DEFAULT_AGENT_CONFIG["watchdog_stall_threshold"],
            heartbeat_interval=60,
        )
        monitor.running = True
    lifecycle = LifecycleManager(
        config={},
        metrics={},
        result_queue=queue,
        reporter=reporter,
        job_processor=_Jobs(),
        heartbeat_sender=sender,
        result_processor=_Loop(),
        health_monitor=monitor,
        run_id=RUN,
        shutdown_timeout=DEFAULT_AGENT_CONFIG["shutdown_timeout"],
    )
    if watchdog:
        lifecycle.watchdog_task = asyncio.create_task(
            monitor.monitor_result_processing()
        )
    lifecycle.running = True
    await asyncio.sleep(0.2)
    started = time.monotonic()
    try:
        await lifecycle.shutdown()
    finally:
        await http_client.aclose_all()
    took = time.monotonic() - started
    return taken, _on_disk(tmp_path), took


@pytest.mark.parametrize("seconds", [0.0, 0.3, 0.6, 1.0, 2.0])
async def test_control_no_watchdog(tmp_path: Path, seconds: float) -> None:
    taken, left, _ = await _stop(tmp_path, watchdog=False, answers=[(seconds, 200)])
    assert left == 1
    assert taken[-1]["stored_reports_count"] == left


@pytest.mark.parametrize("seconds", [0.0, 0.3, 0.6, 1.0, 2.0])
async def test_default_watchdog(tmp_path: Path, seconds: float) -> None:
    """The shipped agent runs its watchdog, which sleeps 30 s and hears no stop."""
    taken, left, took = await _stop(tmp_path, watchdog=True, answers=[(seconds, 200)])
    assert took < 10
    assert left == 1
    assert taken[-1]["stored_reports_count"] == left


async def test_first_stop_taken_but_answered_late(tmp_path: Path) -> None:
    """The server applies the stop after the 3 s the agent waits for it."""
    taken, left, _ = await _stop(
        tmp_path, watchdog=False, answers=[(3.5, 200), (0.0, 200)]
    )
    assert left == 1
    assert taken[-1]["stored_reports_count"] == left


async def test_first_stop_refused_for_a_moment(tmp_path: Path) -> None:
    """A proxy's 502 for the first; the server answers the rest of the stop."""
    taken, left, _ = await _stop(
        tmp_path, watchdog=False, answers=[(0.0, 502), (0.0, 200)]
    )
    assert left == 1
    assert taken and taken[-1]["is_shutdown"] is True
