"""Jobs and reloads around a hold, as the server sees them.

A job a hold cancels or discards is reported failed once the server admits
the agent again, so none stays running or assigned on the server; a cancelled
check reports nothing and frees its slot; and a reload the server did not
serve is tried again at the next heartbeat, at most one fetch a heartbeat.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.agent import http_client
from app.agent.admission import Admission
from app.agent.check_executor import CheckExecutor
from app.agent.job_processor import JobProcessor
from app.shared.agent_protocol import REFUSAL_HEADER, REFUSED
from app.shared.jobs.base import BaseJob
from test_agent_kept_out_held_regenerated import (  # noqa: F401 -- clock and closing are pytest fixtures used by name
    Server,
    _agent,
    _beat,
    _names,
    clock,
    closing,
)

pytestmark = pytest.mark.unit

_JOB_ID = "33333333-3333-3333-3333-333333333333"


class _Blocking(BaseJob):
    job_type = "blocking"
    release = asyncio.Event()
    ran: list[str] = []

    async def execute(self) -> dict[str, Any]:
        _Blocking.ran.append("started")
        await _Blocking.release.wait()
        return {"hosts": 1}


class _Quick(BaseJob):
    job_type = "quick"

    async def execute(self) -> dict[str, Any]:
        return {"hosts": 1}


class JobServer:
    """Job start/results as the backend answers them, recording what it hears."""

    def __init__(self) -> None:
        self.active = True
        self.status: dict[str, str] = {_JOB_ID: "assigned"}  # dispatched
        self.posts: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.posts.append(path)
        job_id = path.split("/")[-2]
        if not self.active:
            return httpx.Response(
                403,
                json={"error": "FORBIDDEN", "message": "Agent is not active"},
                headers={REFUSAL_HEADER: REFUSED},
            )
        if path.endswith("/start"):
            if self.status.get(job_id) == "assigned":
                self.status[job_id] = "running"
        elif path.endswith("/results"):
            self.status[job_id] = json.loads(request.content).get("status", "x")
        return httpx.Response(200, json={"data": {}})


def _processor(server: JobServer, admission: Admission) -> JobProcessor:
    processor = JobProcessor({"server_url": "http://server.test"})
    processor.admission = admission
    admission.on_hold(processor.halt)
    processor.register_job_type(_Blocking)
    processor.register_job_type(_Quick)
    processor.client = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    return processor


# 1. A job a hold cancels is never reported: the server shows it running forever


async def test_a_finished_job_is_reported() -> None:
    server = JobServer()
    admission = Admission()
    admission.admit()
    processor = _processor(server, admission)
    await processor._execute_job({"job_id": _JOB_ID, "job_type": "quick"})
    await processor.client.aclose()
    assert server.status[_JOB_ID] == "completed"


async def test_a_job_cancelled_by_a_hold_is_reported_failed_once_admitted() -> None:
    _Blocking.release = asyncio.Event()
    _Blocking.ran = []
    server = JobServer()
    admission = Admission()
    admission.admit()
    processor = _processor(server, admission)
    task = asyncio.create_task(
        processor._execute_job(
            {"job_id": _JOB_ID, "job_type": "blocking", "timeout_seconds": 3600}
        )
    )
    for _ in range(200):
        await asyncio.sleep(0.005)
        if _Blocking.ran:
            break
    assert server.status[_JOB_ID] == "running"
    # Operator pauses the agent (a marked refusal): the hold cancels the job.
    server.active = False
    admission.hold("paused")
    await asyncio.wait({task}, timeout=5)
    assert task.cancelled()  # control: the hold did cancel it
    # Operator resumes: the agent is admitted again and runs on.
    server.active = True
    admission.admit()
    # What each heartbeat the server answers active does.
    await processor.report_dropped()
    await processor.client.aclose()
    # The backend dispatches only `pending` jobs and reaps no running one:
    # unless the agent says what became of it, it reads running for ever.
    assert server.status[_JOB_ID] != "running", (
        "a job the hold cancelled is never reported: the server shows it "
        f"running for ever (posts heard: {server.posts})"
    )


async def test_a_job_discarded_from_the_queue_is_reported_failed_once_admitted() -> None:
    server = JobServer()
    admission = Admission()
    admission.admit()
    processor = _processor(server, admission)
    # Dispatched by a heartbeat (assigned on the server), still queued.
    await processor.enqueue_jobs([{"job_id": _JOB_ID, "job_type": "quick"}])
    admission.hold("its heartbeat is answered paused")
    assert processor.job_queue.qsize() == 0  # control: discarded
    admission.admit()
    # What each heartbeat the server answers active does.
    await processor.report_dropped()
    await processor.client.aclose()
    assert server.status[_JOB_ID] != "assigned", (
        "a queued job the hold discarded stays assigned for ever: the server "
        "never dispatches it again and nothing reports it"
    )


# 2. A cancelled check run reports nothing and leaves the slot free (control)


class _Slow:
    name = "slow"
    check_id = uuid4()
    config = {"check_type": "tcp", "target": "t:1", "timeout": 30}

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self) -> dict[str, Any]:
        self.started.set()
        await asyncio.sleep(60)
        return {}


async def test_cancelled_check_reports_nothing_and_frees_its_slot() -> None:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    semaphore = asyncio.Semaphore(1)
    metrics = {
        "checks_executed": 0,
        "checks_succeeded": 0,
        "checks_failed": 0,
        "result_queue_max_size": 0,
    }
    last_state: dict[str, Any] = {}
    executor = CheckExecutor({}, metrics, {}, semaphore, queue, last_state, "r")
    slow: Any = _Slow()
    task = asyncio.create_task(executor.run_check(slow))
    await slow.started.wait()
    task.cancel()
    await asyncio.wait({task})
    assert queue.qsize() == 0
    assert metrics["checks_executed"] == 0
    assert last_state == {}
    assert not semaphore.locked()


# 3. Retry storm: /checks failing while heartbeats succeed (control)


class FailingChecksServer(Server):
    def __init__(self, agent_id: UUID) -> None:
        super().__init__(agent_id)
        self.fetches = 0
        self.fail_checks = False
        self.version = "v1"

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/agent/checks":
            self.fetches += 1
            if self.fail_checks:
                return httpx.Response(500, json={"error": "INTERNAL_ERROR"})
        if path == "/api/v1/agent/heartbeat" and self.state == "active":
            self.heartbeats += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "approval_status": "active",
                        "agent_key_accepted": True,
                        "config_version": self.version,
                        "check_sync_interval": 3600,
                    }
                },
            )
        return await super().handle(request)


async def test_failing_checks_fetch_is_one_per_heartbeat_at_most(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    server = FailingChecksServer(uuid4())
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, server.agent_id)
    await agent.load_checks()
    server.state = "disabled"
    await _beat(agent, 2, server)
    assert _names(agent) == []
    server.state = "active"
    server.fail_checks = True
    before = server.fetches
    beats = server.heartbeats
    await _beat(agent, 10, server)
    assert server.fetches - before <= server.heartbeats - beats + 1


# 4. A config change whose fetch fails is not tried at the next heartbeat


async def test_config_change_fetch_failure_is_retried_next_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    server = FailingChecksServer(uuid4())
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, server.agent_id)
    await agent.load_checks()
    await _beat(agent, 2, server)  # baseline version v1, admitted
    # The operator deletes the check: the version moves, but /checks fails once.
    server.version = "v2"
    server.fail_checks = True
    await _beat(agent, 2, server)
    assert server.fetches >= 2  # control: the change was fetched (and failed)
    server.fail_checks = False
    before = server.fetches
    await _beat(agent, 5, server)
    assert server.fetches > before, (
        "a reload for a config change the server did not serve is not tried "
        "again at the next heartbeat (only after check_sync_interval)"
    )
