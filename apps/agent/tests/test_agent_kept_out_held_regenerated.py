"""An agent the server holds out runs no checks, however it learns it.

A held agent (paused, disabled, archived) whose key was regenerated is
answered 200 with its status through the recovery secret, never the marked
403; and a check cache the agent cannot delete still stops the checks it
holds in memory.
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
from app.shared.agent_protocol import (
    AGENT_KEY_REFUSED,
    AGENT_UNKNOWN,
    REFUSAL_HEADER,
    REFUSED,
)
from app.agent.check_manager import CheckManager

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




class RegeneratedServer(Server):
    """The operator disabled the agent AND regenerated its key (a natural
    'lock it out' pair): the old key gets the marked 401 agent-key, which
    precedes the status check, so the agent never sees the marked 403."""

    def __init__(self, agent_id: UUID) -> None:
        super().__init__(agent_id)
        self.regenerated = False

    def _key_refused(self) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": "UNAUTHORIZED", "message": "Invalid agent API key", "errors": []},
            headers={REFUSAL_HEADER: AGENT_KEY_REFUSED},
        )

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not self.regenerated or path not in (
            "/api/v1/agent/heartbeat",
            "/api/v1/agent/checks",
        ):
            return await super().handle(request)
        if path == "/api/v1/agent/heartbeat":
            self.heartbeats += 1
            if request.headers.get("X-Agent-Recovery-Secret") == SECRET:
                # authenticate_heartbeat falls back to the secret on the 401;
                # process_heartbeat (not using the key) raises nothing and
                # reads the status back.
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "approval_status": self.state,
                            "agent_key_accepted": False,
                            "config_version": "v1",
                        }
                    },
                )
            return self._key_refused()
        return self._key_refused()


async def test_a_disabled_agent_runs_no_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = RegeneratedServer(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    server.state = "disabled"
    await _beat(agent, 5, server)
    assert _names(agent) == []


@pytest.mark.parametrize("held", ["disabled", "paused", "archived"])
async def test_held_and_regenerated_agent_runs_no_checks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
    closing: None,
    held: str,
) -> None:
    old = uuid4()
    server = RegeneratedServer(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    agent.heartbeat_sender.check_sync_interval = 0  # sync at every 200
    await agent.load_checks()
    assert _names(agent) == ["db-probe"]

    server.state = held
    server.regenerated = True
    await _beat(agent, 6, server)

    in_memory = _names(agent)
    restarted = _agent(monkeypatch, tmp_path, old)
    await restarted.load_checks()
    after_restart = _names(restarted)
    assert (in_memory, after_restart) == ([], []), (
        f"{held}+regenerated: still runs {in_memory} in memory and "
        f"{after_restart} after a restart"
    )


async def test_cache_that_cannot_be_deleted_still_stops_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """A cache file the agent cannot unlink (a read-only or foreign-owned data
    dir): the in-memory checks must still stop."""
    old = uuid4()
    server = Server(old)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.load_checks()
    assert _names(agent) == ["db-probe"]

    def unlink_refused(self: CheckManager) -> None:
        raise OSError(30, "Read-only file system", str(self.cache_file))

    monkeypatch.setattr(CheckManager, "drop_checks_cache", unlink_refused)
    server.state = "disabled"
    await _beat(agent, 5, server)
    assert _names(agent) == [], "cache unlink failed, so the checks kept running"
