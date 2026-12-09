"""An agent the server no longer knows registers again, on the server's word only.

The server answers 404 marked `X-LuxSwirl-Refused: agent-unknown` when it has
no row for the agent a request names (deleted, or its database reset). The
agent acts on that mark from the heartbeat and from the checks fetch alike,
under the backoff of `register_again_when_forgotten`, and replaces its
credentials only once the server has taken the new registration. A 404 without
the mark (a proxy's page, a server from before the mark) is temporary: the
credentials are kept and the request goes out again at the usual interval.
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
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER

pytestmark = pytest.mark.unit

REG_KEY = "luxswirl_rk_shared"
AGENT_KEY = "luxswirl_ak_kept"
SECRET = "luxswirl_rs_" + "ef" * 32
NEW_SECRET = "luxswirl_rs_" + "ab" * 32
SERVER_URL = "https://server.example"


class Server:
    """The LuxSwirl server, with switches for forgetting an agent, refusing a
    registration, a proxy in front, and marking every 404."""

    def __init__(self, known: set[UUID]) -> None:
        self.known = known
        self.registered: list[UUID] = []
        self.register_answers: list[int] = []  # statuses to answer first
        self.heartbeats = 0
        self.check_fetches = 0
        self.proxy_404 = False  # a proxy answering 404 in nginx's words
        self.unmarked = False  # a server from before the mark
        self.forget_everyone = False  # marks 404 on every agent it is asked about
        self.clock: list[float] | None = None  # moved per heartbeat when set
        self.seconds_per_heartbeat = 0.0

    def _not_found(self, agent_id: UUID) -> httpx.Response:
        headers = {} if self.unmarked else {REFUSAL_HEADER: AGENT_UNKNOWN}
        return httpx.Response(
            404,
            json={
                "error": "NOT_FOUND",
                "message": f"Agent not found: {agent_id}",
                "errors": [],
                "request_id": "r",
            },
            headers=headers,
        )

    def _unknown(self, agent_id: UUID) -> bool:
        return self.forget_everyone or agent_id not in self.known

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if self.proxy_404:
            if path == "/api/v1/agent/heartbeat":
                self.heartbeats += 1
            return httpx.Response(
                404,
                text="<html><head><title>404 Not Found</title></head></html>",
                headers={"content-type": "text/html"},
            )
        if path == "/api/v1/agent/register":
            if self.register_answers:
                code = self.register_answers.pop(0)
                return httpx.Response(
                    code,
                    json={"error": "RATE_LIMITED", "message": "x", "errors": []},
                    headers={"Retry-After": "3600"},
                )
            agent_id = uuid4()
            self.registered.append(agent_id)
            self.known.add(agent_id)
            return httpx.Response(
                201,
                json={
                    "data": {
                        "agent_id": str(agent_id),
                        "status": "pending",
                        "message": "registered",
                        "recovery_secret": NEW_SECRET,
                    }
                },
            )
        if path == "/api/v1/agent/heartbeat":
            self.heartbeats += 1
            if self.clock is not None:
                self.clock[0] += self.seconds_per_heartbeat
            agent_id = UUID(json.loads(request.content)["agent_id"])
            if self._unknown(agent_id):
                return self._not_found(agent_id)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "approval_status": "pending"
                        if agent_id in self.registered
                        else "active",
                        "agent_key_accepted": True,
                    }
                },
            )
        if path == "/api/v1/agent/checks":
            self.check_fetches += 1
            agent_id = UUID(request.url.params["agent_id"])
            if self._unknown(agent_id):
                return self._not_found(agent_id)
            return httpx.Response(200, json={"data": {"checks": []}})
        return httpx.Response(200, json={"data": {}})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(registration_module, "_monotonic", lambda: now[0])
    return now


@pytest_asyncio.fixture
async def closing() -> AsyncIterator[None]:
    yield
    await http_client.aclose_all()


def _serve(server: Server) -> None:
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )


def _creds_path(tmp_path: Path) -> Path:
    return tmp_path / "agent_credentials.json"


def _agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent_id: UUID
) -> LuxSwirlAgent:
    """An approved agent: its id, its own key and its recovery secret on disk."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    creds_path = _creds_path(tmp_path)
    AgentCredentials(str(creds_path)).save(agent_id, AGENT_KEY, SECRET)
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(creds_path))
    )
    agent = LuxSwirlAgent(
        {
            "server_url": SERVER_URL,
            "auth_key": REG_KEY,
            "report_storage_path": str(tmp_path / "reports"),
            "resource_monitoring_enabled": False,
            "heartbeat_interval": 0.01,
            "check_sync_interval": 3600,
        }
    )
    agent.heartbeat_sender.process = SimpleNamespace(
        cpu_percent=lambda interval=None: 0.0,
        memory_info=lambda: SimpleNamespace(rss=1024 * 1024),
    )
    return agent


def _on_disk(tmp_path: Path) -> AgentCredentials:
    stored = AgentCredentials(str(_creds_path(tmp_path)))
    assert stored.load(), "the credentials file is gone"
    return stored


async def _beat(agent: LuxSwirlAgent, beats: int, server: Server) -> None:
    """Run the agent's real heartbeat loop for `beats` heartbeats."""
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


async def test_an_agent_deleted_while_running_registers_again_from_the_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = Server(known={old})
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, old)
    await agent.check_manager.load_checks()
    await _beat(agent, 3, server)
    assert server.registered == []

    server.known.discard(old)  # the operator deletes the agent
    await _beat(agent, 10, server)

    assert len(server.registered) == 1, (
        f"{server.heartbeats} heartbeats, {server.check_fetches} check fetches, "
        "no re-registration"
    )
    stored = _on_disk(tmp_path)
    assert stored.agent_id == server.registered[0]
    assert stored.api_key is None
    assert stored.recovery_secret == NEW_SECRET
    # The new pending agent proves itself with the registration key.
    assert agent.config["auth_key"] == REG_KEY


async def test_a_pending_agent_deleted_registers_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    server = Server(known=set())
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, uuid4())
    await agent.check_manager.load_checks()  # the server never knew it
    assert len(server.registered) == 1
    await _beat(agent, 3, server)
    assert len(server.registered) == 1

    server.known.discard(server.registered[0])  # the pending agent is deleted
    clock[0] += 3 * 3600.0
    await _beat(agent, 10, server)

    assert len(server.registered) == 2, (
        f"{server.heartbeats} heartbeats, {server.check_fetches} check fetches"
    )
    assert _on_disk(tmp_path).agent_id == server.registered[1]


async def test_a_refused_reregistration_is_tried_again_and_keeps_the_old_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """Registration answers 429 once (5/hour per address, shared behind a NAT):
    the old credentials stay on disk, and a later heartbeat tries again."""
    old = uuid4()
    server = Server(known=set())
    server.register_answers = [429]
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, old)

    await _beat(agent, 5, server)

    assert server.registered == []
    assert server.register_answers == [], "no registration was tried"
    stored = _on_disk(tmp_path)
    assert (stored.agent_id, stored.api_key, stored.recovery_secret) == (
        old,
        AGENT_KEY,
        SECRET,
    )

    clock[0] += registration_module._REGISTER_AGAIN_WAIT + 1.0
    await _beat(agent, 5, server)

    assert len(server.registered) == 1, (
        f"{server.heartbeats} heartbeats, never registered again"
    )
    assert _on_disk(tmp_path).agent_id == server.registered[0]


async def test_a_reregistration_the_disk_refuses_is_held_in_memory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = Server(known=set())
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, old)
    monkeypatch.setattr(agent.credentials, "save", lambda *a, **kw: False)

    await _beat(agent, 5, server)

    assert len(server.registered) == 1
    assert agent.credentials.agent_id == server.registered[0]
    assert agent.credentials.unsaved
    assert agent.config["agent_id"] == server.registered[0]
    # Nothing on disk was cleared: the old file is whole until a save succeeds.
    assert _on_disk(tmp_path).agent_id == old


@pytest.mark.parametrize("unmarked_server", [False, True], ids=["proxy", "old-server"])
async def test_a_404_without_the_mark_never_touches_the_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
    closing: None,
    unmarked_server: bool,
) -> None:
    """A proxy's HTML 404, or an app 404 with no mark, on the checks fetch and
    every heartbeat: temporary. Nothing is registered, nothing is cleared."""
    old = uuid4()
    server = Server(known=set())
    if unmarked_server:
        server.unmarked = True
    else:
        server.proxy_404 = True
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, old)

    await agent.check_manager.load_checks()
    await _beat(agent, 10, server)

    assert server.registered == []
    assert server.heartbeats >= 10
    stored = _on_disk(tmp_path)
    assert (stored.agent_id, stored.api_key, stored.recovery_secret) == (
        old,
        AGENT_KEY,
        SECRET,
    )
    assert agent.config["agent_id"] == old


async def test_a_server_marking_every_404_registers_a_handful_of_times(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """Every heartbeat answered agent-unknown, for ten simulated hours (one
    heartbeat every three minutes): the backoff bounds the registrations."""
    server = Server(known=set())
    server.forget_everyone = True
    server.clock = clock
    server.seconds_per_heartbeat = 180.0
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, uuid4())

    await _beat(agent, 200, server)

    assert server.heartbeats >= 200
    # At once, then 300 s, 600 s, 1200 s, 2400 s, then an hour apart.
    assert 2 <= len(server.registered) <= 14, len(server.registered)


async def test_a_marked_404_on_the_checks_fetch_registers_again_without_clearing_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    old = uuid4()
    server = Server(known=set())
    server.register_answers = [429]
    _serve(server)
    agent = _agent(monkeypatch, tmp_path, old)

    await agent.check_manager.load_checks()

    assert server.registered == []
    assert _on_disk(tmp_path).agent_id == old
