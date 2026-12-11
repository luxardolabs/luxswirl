"""Jobs and restarts of an agent the server holds out.

A running job is cancelled, a queued one is not started, and a heartbeat
answered with a held status takes no jobs, with authentication off too; a
restart after a disable and a regenerated key runs nothing from the cache;
and a re-enabled agent gets its checks back.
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
from app.shared.agent_protocol import REFUSAL_HEADER, REFUSED
from app.shared.jobs.base import BaseJob
from test_agent_kept_out_held_regenerated import (  # noqa: F401 -- clock and closing are pytest fixtures used by name
    CHECK,
    RegeneratedServer,
    Server,
    _agent,
    _beat,
    _names,
    clock,
    closing,
)

pytestmark = pytest.mark.unit

_JOB_ID = "22222222-2222-2222-2222-222222222222"


class _Blocking(BaseJob):
    job_type = "blocking"
    release = asyncio.Event()
    ran: list[str] = []

    async def execute(self) -> dict[str, Any]:
        _Blocking.ran.append("started")
        await _Blocking.release.wait()
        _Blocking.ran.append("finished")
        return {"hosts": 1}


class _Recorded(BaseJob):
    job_type = "recorded"
    ran: list[str] = []

    async def execute(self) -> dict[str, Any]:
        _Recorded.ran.append("run")
        return {"hosts": 1}


# 1. A job already running outlives the drop ----------------------------------


async def test_a_running_job_is_cancelled_by_the_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    _Blocking.release = asyncio.Event()
    _Blocking.ran = []
    old = uuid4()
    server = Server(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    agent.job_processor.register_job_type(_Blocking)
    agent.job_processor.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"data": {}})
        )
    )
    job = asyncio.create_task(
        agent.job_processor._execute_job(
            {"job_id": _JOB_ID, "job_type": "blocking", "timeout_seconds": 3600}
        )
    )
    for _ in range(100):
        await asyncio.sleep(0.01)
        if _Blocking.ran:
            break
    assert _Blocking.ran == ["started"]

    server.state = "disabled"  # heartbeat: 403 marked refused
    await _beat(agent, 4, server)
    try:
        assert _names(agent) == []  # control: the checks did drop
        assert job.done(), "a running job outlives the agent being held out"
        assert job.cancelled()
    finally:
        _Blocking.release.set()
        await asyncio.wait({job}, timeout=5)
        await agent.job_processor.client.aclose()


# 2. Disabled + key regenerated: the start notice is a 401, so the job runs --


def _processor(start: httpx.Response) -> JobProcessor:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return start
        return httpx.Response(200, json={"data": {}})

    processor = JobProcessor({"server_url": "http://server.test"})
    processor.register_job_type(_Recorded)
    processor.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return processor


async def test_a_disabled_agents_job_start_403_does_not_run() -> None:
    _Recorded.ran = []
    processor = _processor(
        httpx.Response(
            403, json={"error": "FORBIDDEN"}, headers={REFUSAL_HEADER: REFUSED}
        )
    )
    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})
    assert _Recorded.ran == []


async def test_disabled_and_regenerated_job_still_runs() -> None:
    """verify_agent_token judges the key first: the old key on a disabled
    agent is a 401 (marked `refused` by AgentProtocolRoute), never the 403."""
    _Recorded.ran = []
    processor = _processor(
        httpx.Response(
            401,
            json={"error": "UNAUTHORIZED", "message": "Invalid agent API key"},
            headers={REFUSAL_HEADER: REFUSED, "WWW-Authenticate": "Bearer"},
        )
    )
    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})
    assert _Recorded.ran == [], "disabled+regenerated agent ran a queued job"


# 3. Auth off: a held status in a 200 still hands the agent its jobs ----------


class AuthOffServer(Server):
    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/agent/heartbeat" and self.state == "disabled":
            self.heartbeats += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "approval_status": "disabled",
                        "agent_key_accepted": True,
                        "config_version": "v1",
                        "jobs": [
                            {"job_id": _JOB_ID, "job_type": "recorded", "params": {}}
                        ],
                    }
                },
            )
        if request.url.path == "/api/v1/agent/checks" and self.state == "disabled":
            return httpx.Response(
                200, json={"data": {"checks": [CHECK], "config_version": "v1"}}
            )
        return await super().handle(request)


async def test_auth_off_held_agent_still_takes_jobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = AuthOffServer(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    queued: list[Any] = []

    async def record(jobs: list[dict[str, Any]]) -> None:
        queued.extend(jobs)

    monkeypatch.setattr(agent.job_processor, "enqueue_jobs", record)
    server.state = "disabled"
    await _beat(agent, 3, server)
    assert _names(agent) == []  # control: checks dropped on the held status
    assert queued == [], "held status in the 200, yet its jobs are queued to run"


# 4. Stopped while disabled AND regenerated: restart runs the cached checks --


async def test_restart_after_disable_and_regenerate_runs_cached_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = RegeneratedServer(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()  # active: the cache holds db-probe
    assert _names(agent) == ["db-probe"]
    # stopped; meanwhile the operator disables it and regenerates its key
    server.state = "disabled"
    server.regenerated = True
    restarted = _agent(monkeypatch, tmp_path, old)
    await restarted.load_checks()
    assert _names(restarted) == [], (
        "a held agent restarts onto its cached checks (the 401 agent-key "
        "falls back to the cache)"
    )


async def test_a_restart_after_disable_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = Server(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    server.state = "disabled"
    restarted = _agent(monkeypatch, tmp_path, old)
    await restarted.load_checks()
    assert _names(restarted) == []


# 5. Coming back: restart while held+regenerated, then re-enabled ------------


async def test_reenabled_after_restart_while_held_regenerated_gets_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = RegeneratedServer(old)
    new_key = "luxswirl_ak_new"

    async def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/recover-key"):
            if server.state != "active":
                return httpx.Response(403, headers={REFUSAL_HEADER: REFUSED})
            server.regenerated = False
            return httpx.Response(
                200, json={"data": {"agent_id": str(old), "api_key": new_key}}
            )
        if (
            server.regenerated
            and server.state == "active"
            and path == "/api/v1/agent/heartbeat"
            and request.headers.get("X-Agent-Recovery-Secret")
        ):
            server.heartbeats += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "approval_status": "active",
                        "agent_key_accepted": False,
                        "config_version": "v1",
                    }
                },
            )
        return await server.handle(request)

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    server.state = "disabled"
    server.regenerated = True
    await _beat(agent, 4, server)
    assert _names(agent) == []
    restarted = _agent(monkeypatch, tmp_path, old)
    await restarted.load_checks()
    await _beat(restarted, 3, server)
    assert _names(restarted) == []
    server.state = "active"
    await _beat(restarted, 6, server)
    assert _names(restarted) == ["db-probe"]
