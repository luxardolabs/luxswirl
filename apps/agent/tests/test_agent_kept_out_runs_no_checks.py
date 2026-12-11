"""What an agent runs once the server keeps it out.

Once the server refuses the agent (its 403 marked `refused`: disabled) or
forgets it (its 404 marked `agent-unknown`: deleted, then registered again as
a new pending agent), the checks it was handed no longer run, in memory or,
after a restart, from its check cache.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from app.agent import core as core_module
from app.agent import http_client
from app.agent import registration as registration_module
from app.agent.core import LuxSwirlAgent
from app.agent.credentials import AgentCredentials
from app.checks.tcp import TCPCheck
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER, REFUSED

pytestmark = pytest.mark.unit

REG_KEY = "luxswirl_rk_shared"
AGENT_KEY = "luxswirl_ak_kept"
SECRET = "luxswirl_rs_" + "ef" * 32
NEW_SECRET = "luxswirl_rs_" + "ab" * 32
SERVER_URL = "https://server.example"
CHECK = {
    "id": str(uuid4()),
    "display_name": "db-probe",
    "check_type": "tcp",
    "target": "10.0.0.5:5432",
    "interval_seconds": 60,
    "enabled": True,
}


class Server:
    def __init__(self, agent_id: UUID) -> None:
        self.agent_id = agent_id
        self.state = "active"  # active | disabled | deleted
        self.registered: list[UUID] = []
        self.heartbeats = 0

    def _refused(self) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": "FORBIDDEN", "message": "Agent is not active", "errors": []},
            headers={REFUSAL_HEADER: REFUSED},
        )

    def _unknown(self) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": "NOT_FOUND", "message": "Agent not found", "errors": []},
            headers={REFUSAL_HEADER: AGENT_UNKNOWN},
        )

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/agent/register":
            new = uuid4()
            self.registered.append(new)
            return httpx.Response(
                201,
                json={
                    "data": {
                        "agent_id": str(new),
                        "status": "pending",
                        "message": "registered",
                        "recovery_secret": NEW_SECRET,
                    }
                },
            )
        if path == "/api/v1/agent/heartbeat":
            self.heartbeats += 1
            agent_id = UUID(json.loads(request.content)["agent_id"])
        elif path == "/api/v1/agent/checks":
            agent_id = UUID(request.url.params["agent_id"])
        else:
            return httpx.Response(200, json={"data": {}})
        if agent_id in self.registered:  # the new pending agent
            if path.endswith("/checks"):
                return self._refused()
            return httpx.Response(
                200, json={"data": {"approval_status": "pending"}}
            )
        if self.state == "deleted":
            return self._unknown()
        if self.state == "disabled":
            return self._refused()
        if path.endswith("/checks"):
            return httpx.Response(
                200, json={"data": {"checks": [CHECK], "config_version": "v1"}}
            )
        return httpx.Response(
            200,
            json={"data": {"approval_status": "active", "agent_key_accepted": True}},
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(registration_module, "_monotonic", lambda: now[0])
    return now


@pytest_asyncio.fixture
async def closing() -> AsyncIterator[None]:
    yield
    await http_client.aclose_all()


def _agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent_id: UUID) -> LuxSwirlAgent:
    creds_path = tmp_path / "agent_credentials.json"
    if not creds_path.exists():
        AgentCredentials(str(creds_path)).save(agent_id, AGENT_KEY, SECRET)
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(creds_path))
    )
    agent = LuxSwirlAgent(
        {
            "server_url": SERVER_URL,
            "auth_key": REG_KEY,
            "report_storage_path": str(tmp_path / "reports"),
            "checks_cache_file": str(tmp_path / "checks_cache.json"),
            "resource_monitoring_enabled": False,
            "heartbeat_interval": 0.01,
            "check_sync_interval": 3600,
        }
    )
    agent.register_check_type("tcp", TCPCheck)
    agent.heartbeat_sender.process = SimpleNamespace(
        cpu_percent=lambda interval=None: 0.0,
        memory_info=lambda: SimpleNamespace(rss=1024 * 1024),
    )
    return agent


async def _beat(agent: LuxSwirlAgent, beats: int, server: Server) -> None:
    sender = agent.heartbeat_sender
    sender.start()
    task = asyncio.create_task(sender.send_heartbeat())
    start = server.heartbeats
    for _ in range(4000):
        await asyncio.sleep(0.005)
        if server.heartbeats - start >= beats:
            break
    sender.stop()
    await asyncio.wait_for(task, 10)


def _names(agent: LuxSwirlAgent) -> list[str]:
    return [check.name for check in agent.checks]


async def test_an_active_agent_runs_its_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = Server(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    await _beat(agent, 3, server)
    assert _names(agent) == ["db-probe"]


@pytest.mark.parametrize("held", ["disabled", "deleted"])
async def test_a_kept_out_agent_runs_no_checks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
    closing: None,
    held: str,
) -> None:
    old = uuid4()
    server = Server(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    assert _names(agent) == ["db-probe"]

    server.state = held  # the operator disables (or deletes) it
    await _beat(agent, 5, server)
    if held == "deleted":
        assert len(server.registered) == 1  # back as a new pending agent

    # In memory: the main loop runs every check in agent.checks.
    in_memory = _names(agent)
    # After a restart: the checks come from the cache when the fetch fails.
    restarted = _agent(monkeypatch, tmp_path, old)
    await restarted.load_checks()
    after_restart = _names(restarted)

    assert (in_memory, after_restart) == ([], []), (
        f"{held}: the agent still runs {in_memory} in memory and "
        f"{after_restart} after a restart"
    )
