"""A stop says what stays on disk, and is the agent's last word.

The shutdown heartbeat said 0 stored batches and no dead-letter count whatever the
agent held, so the server cleared both figures while the batches were still there. And
the heartbeat loop, stopped while it measured, sent one more after it.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.agent import http_client
from app.agent.credentials import AgentCredentials
from app.agent.heartbeat import HeartbeatSender
from app.agent.report_storage import StorageUnavailableError
from app.agent.reporter import Reporter

pytestmark = pytest.mark.unit

RUN = "6f0f5f0e-3b1c-4c1d-9b55-6c1b1c0f3a11"
OLDEST = 1_760_000_000.0


@pytest_asyncio.fixture
async def posted() -> AsyncIterator[list[dict[str, Any]]]:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {}})

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    try:
        yield bodies
    finally:
        await http_client.aclose_all()


class _Jobs:
    def get_stats(self) -> dict[str, Any]:
        return {}


class _Process:
    """Takes a moment to measure, as the real one does (5 s)."""

    rss = 64 * 1024 * 1024

    def cpu_percent(self, interval: float) -> float:
        time.sleep(0.3)
        return 1.0

    def memory_info(self) -> _Process:
        return self


def _sender(reporter: Any) -> HeartbeatSender:
    sender = HeartbeatSender(
        config={
            "agent_id": "a1",
            "server_url": "https://server.example",
            "auth_key": "k",
            "resource_monitoring_enabled": False,
        },
        metrics={
            "start_time": time.monotonic(),
            "checks_executed": 0,
            "checks_succeeded": 0,
            "checks_failed": 0,
            "result_queue_max_size": 0,
            "heartbeats": 0,
        },
        reporter=reporter,
        job_processor=_Jobs(),
        credentials=AgentCredentials(),
        process=_Process(),
        on_config_reload=None,
        on_agent_approved=None,
    )
    sender.run_id = RUN
    return sender


async def _reporter(tmp_path: Path, *, pending: int = 0, dead: int = 0) -> Reporter:
    reporter = Reporter(
        {
            "agent_id": "a1",
            "server_url": "https://server.example",
            "auth_key": "k",
            "report_storage_path": str(tmp_path),
        }
    )
    await reporter._init_storage()
    payload = gzip.compress(b"[]")
    conn = sqlite3.connect(str(tmp_path / "pending_reports.db"))
    try:
        for number in range(pending):
            conn.execute(
                "INSERT INTO pending_batches (agent_id, created_at, batch_size, payload)"
                " VALUES ('a1', ?, 1, ?)",
                (OLDEST + number, payload),
            )
        for number in range(dead):
            conn.execute(
                "INSERT INTO dead_letters (created_at, failed_at, "
                "status_code, response_body, batch_size, payload) "
                "VALUES (?, ?, 422, 'refused', 1, ?)",
                (OLDEST + number, OLDEST + number, payload),
            )
        conn.commit()
    finally:
        conn.close()
    return reporter


async def test_a_stop_says_what_is_still_on_disk(
    posted: list[dict[str, Any]], tmp_path: Path
) -> None:
    sender = _sender(await _reporter(tmp_path, pending=2, dead=1))

    await sender.send_shutdown_heartbeat(RUN)

    (body,) = posted
    assert body["is_shutdown"] is True
    assert body["stored_reports_count"] == 2
    assert body["stored_reports_oldest_timestamp"] == OLDEST
    assert body["dead_letter_count"] == 1
    assert body["dead_letters_ever"] == 1


async def test_a_stop_with_nothing_on_disk_says_so(
    posted: list[dict[str, Any]], tmp_path: Path
) -> None:
    await _sender(await _reporter(tmp_path)).send_shutdown_heartbeat(RUN)

    assert posted[0]["stored_reports_count"] == 0
    assert posted[0]["dead_letter_count"] == 0


@pytest.mark.parametrize("slow", [False, True])
async def test_a_store_that_cannot_be_read_is_unknown_and_the_stop_is_still_said(
    posted: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, slow: bool
) -> None:
    monkeypatch.setattr("app.agent.heartbeat.STORED_FIGURES_SECONDS", 0.05)

    class _Unreadable:
        def stored_figures(self) -> dict[str, Any]:
            if slow:
                time.sleep(0.3)
                return {"stored_reports_count": 9, "dead_letter_count": 9}
            raise StorageUnavailableError

    await _sender(_Unreadable()).send_shutdown_heartbeat(RUN)

    assert posted[0]["is_shutdown"] is True
    # Left out: the server keeps what it knew.
    assert not {"stored_reports_count", "dead_letter_count"} & set(posted[0])


async def test_a_running_agent_that_cannot_read_its_store_says_nothing_of_it(
    posted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reporter = await _reporter(tmp_path, pending=2)

    def broken() -> None:
        raise StorageUnavailableError

    monkeypatch.setattr(reporter, "_get_metrics_sync", broken)
    sender = _sender(reporter)
    sender.start()
    loop = asyncio.create_task(sender.send_heartbeat())
    while not posted:
        await asyncio.sleep(0.01)
    sender.stop()
    await asyncio.wait_for(loop, 5)
    assert not {"stored_reports_count", "dead_letter_count"} & set(posted[0])


async def test_nothing_is_sent_after_the_stop_and_each_heartbeat_names_its_run(
    posted: list[dict[str, Any]], tmp_path: Path
) -> None:
    sender = _sender(await _reporter(tmp_path))
    sender.heartbeat_interval = 0.05
    sender.start()
    loop = asyncio.create_task(sender.send_heartbeat())
    while not posted:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.15)  # its next one is being measured

    sender.stop()
    await sender.send_shutdown_heartbeat(RUN)
    await asyncio.wait_for(loop, 5)

    assert [body.get("is_shutdown", False) for body in posted] == [False, True]
    assert [body["agent_run_id"] for body in posted] == [RUN, RUN]
    assert posted[0]["status"] == "online"
