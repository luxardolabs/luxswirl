"""What an admitted agent stops, and starts again, around a hold.

A hold cancels every check run in flight (waiting for a slot, or between
retries); a re-admitted agent whose one fetch fails fetches again at the next
heartbeat; and stopping the job processor cancels the job it is running.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent import http_client
from app.agent.job_processor import JobProcessor
from app.shared.jobs.base import BaseJob
from test_agent_kept_out_held_regenerated import (
    Server,
    _agent,
    _beat,
    _names,
)

pytestmark = pytest.mark.unit


async def _loaded(monkeypatch, tmp_path):
    old = uuid4()
    server = Server(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    assert _names(agent) == ["db-probe"]
    check = agent.checks[0]
    attempts: list[float] = []

    async def failing_run() -> dict[str, Any]:
        attempts.append(asyncio.get_running_loop().time())
        return {
            "check_id": str(check.check_id),
            "display_name": check.name,
            "check_type": "tcp",
            "target": check.config["target"],
            "success": False,
            "latency_ms": None,
            "error": "refused",
        }

    monkeypatch.setattr(check, "run", failing_run)
    return server, agent, check, attempts


def _schedule(agent, check) -> asyncio.Task[None]:
    """As the main loop does: a task kept in `_check_tasks`."""
    task = asyncio.create_task(agent.run_check(check))
    agent._check_tasks.add(task)
    task.add_done_callback(agent._check_tasks.discard)
    return task


async def _settle(task: asyncio.Task[None]) -> None:
    done, _pending = await asyncio.wait({task}, timeout=3)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=3)


async def test_a_failing_check_retries_when_not_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    _server, agent, check, attempts = await _loaded(monkeypatch, tmp_path)
    check.config.update(
        {"interval": 60, "timeout": 0.05, "retry_attempts": 3, "retry_interval": 0.05}
    )
    task = _schedule(agent, check)
    await asyncio.wait_for(task, 5)
    assert len(attempts) == 4  # control: the retries do run


async def test_a_check_between_retries_attempts_no_more_after_the_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    _server, agent, check, attempts = await _loaded(monkeypatch, tmp_path)
    check.config.update(
        {"interval": 60, "timeout": 0.05, "retry_attempts": 3, "retry_interval": 0.2}
    )
    task = _schedule(agent, check)
    for _ in range(200):
        await asyncio.sleep(0.005)
        if attempts:
            break
    assert len(attempts) == 1
    agent.admission.hold("the server answered disabled")
    assert _names(agent) == []  # control: the list did drop
    await _settle(task)
    assert len(attempts) == 1, (
        f"a held agent ran {len(attempts) - 1} more attempt(s) of a dropped check"
    )


async def test_a_check_queued_for_a_slot_does_not_run_after_the_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    _server, agent, check, attempts = await _loaded(monkeypatch, tmp_path)
    check.config.update({"interval": 60, "timeout": 0.05, "retry_attempts": 0})
    # Every slot busy (max_concurrent_checks running slow checks).
    held_slots = 0
    while not agent.semaphore.locked():
        await agent.semaphore.acquire()
        held_slots += 1
    task = _schedule(agent, check)  # due before the hold, queued for a slot
    await asyncio.sleep(0.05)
    assert attempts == []
    agent.admission.hold("the server answered paused")
    assert _names(agent) == []
    for _ in range(held_slots):
        agent.semaphore.release()
    await _settle(task)
    assert attempts == [], "a held agent started a dropped check after the hold"
    assert agent.result_queue.empty(), "and queued its result for the server"


class _FlakyChecksServer(Server):
    """The backend's answers: 200 active heartbeat with the server default
    check_sync_interval (60 s); /checks fails once with a 503 (a restart)."""

    def __init__(self, agent_id) -> None:
        super().__init__(agent_id)
        self.fail_next_checks = False

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/agent/checks" and self.fail_next_checks:
            self.fail_next_checks = False
            return httpx.Response(503, text="upstream unavailable")
        response = await super().handle(request)
        if (
            request.url.path == "/api/v1/agent/heartbeat"
            and response.status_code == 200
        ):
            body = response.json()
            body["data"].update({"check_sync_interval": 60, "config_version": "v1"})
            return httpx.Response(200, json=body)
        return response


async def test_a_readmitted_agent_whose_fetch_fails_fetches_again_next_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = _FlakyChecksServer(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    await _beat(agent, 2, server)
    assert _names(agent) == ["db-probe"]
    server.state = "disabled"
    await _beat(agent, 2, server)
    assert _names(agent) == []  # control: held
    server.state = "active"
    server.fail_next_checks = True
    await _beat(agent, 20, server)  # 20 heartbeats, all answered active
    assert not agent.admission.held
    assert _names(agent) == ["db-probe"], (
        "admitted, the server serving checks, yet it runs none until the next "
        "check_sync_interval"
    )


class _Blocking(BaseJob):
    job_type = "blocking"
    events: list[str] = []
    release: asyncio.Event | None = None

    async def execute(self) -> dict[str, Any]:
        _Blocking.events.append("started")
        try:
            assert _Blocking.release is not None
            await _Blocking.release.wait()
        except asyncio.CancelledError:
            _Blocking.events.append("cancelled")
            raise
        _Blocking.events.append("finished")
        return {}


async def test_stop_cancels_the_job_the_worker_is_running() -> None:
    _Blocking.events = []
    _Blocking.release = asyncio.Event()
    processor = JobProcessor({"server_url": "http://server.test"})
    processor.register_job_type(_Blocking)
    await processor.start()
    await processor.client.aclose()
    processor.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"data": {"status": "running"}})
        )
    )
    await processor.enqueue_jobs(
        [{"job_id": "33333333-3333-3333-3333-333333333333", "job_type": "blocking"}]
    )
    for _ in range(300):
        await asyncio.sleep(0.01)
        if _Blocking.events:
            break
    assert _Blocking.events == ["started"]  # control: the worker runs it
    await processor.stop()
    await asyncio.sleep(0.05)
    try:
        assert "cancelled" in _Blocking.events, (
            "stop() returned with the worker's job still running"
        )
    finally:
        _Blocking.release.set()
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("hold", [False, True], ids=["admitted", "held"])
async def test_a_failed_fetch_keeps_the_checks_served_when_no_cache_can_be_written(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
    closing: None,
    hold: bool,
) -> None:
    server = _FlakyChecksServer(uuid4())
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, server.agent_id)
    monkeypatch.setattr(agent.check_manager, "save_checks_cache", lambda *_: None)
    await agent.load_checks()
    assert _names(agent) == ["db-probe"]
    if hold:
        agent.admission.hold("the server answered disabled")
    server.fail_next_checks = True
    await agent.load_checks()
    assert _names(agent) == ([] if hold else ["db-probe"])
