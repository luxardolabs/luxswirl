"""What a re-registration on the server's marked 404 does to the agent's state.

The credentials on disk across a failed save and a restart, the clients a
re-registration moves to the registration key, the backoff across a second
delete and across registrations the server refuses, and the mark on a status
other than 404.
"""

from __future__ import annotations

import errno
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from app.agent import core as core_module
from app.agent import credentials as credentials_module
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
    def __init__(self, known: set[UUID]) -> None:
        self.known = known
        self.registered: list[UUID] = []
        self.register_status: int | None = None
        self.seen: list[tuple[str, dict[str, str]]] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append((path, dict(request.headers)))
        if path == "/api/v1/agent/register":
            if self.register_status is not None:
                return httpx.Response(
                    self.register_status,
                    json={"error": "X", "message": "x", "errors": []},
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
        if path == "/api/v1/agent/checks":
            agent_id = UUID(request.url.params["agent_id"])
        elif path == "/api/v1/agent/heartbeat":
            agent_id = UUID(json.loads(request.content)["agent_id"])
        else:
            return httpx.Response(200, json={"data": {}})
        if agent_id not in self.known:
            return httpx.Response(
                404,
                json={"error": "NOT_FOUND", "message": "x", "errors": []},
                headers={REFUSAL_HEADER: AGENT_UNKNOWN},
            )
        if path == "/api/v1/agent/checks":
            # A pending agent is refused its checks.
            return httpx.Response(
                403,
                json={"error": "FORBIDDEN", "message": "x", "errors": []},
                headers={REFUSAL_HEADER: "refused"},
            )
        return httpx.Response(200, json={"data": {"approval_status": "pending"}})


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


def _new_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LuxSwirlAgent:
    creds_path = tmp_path / "agent_credentials.json"
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(creds_path))
    )
    config: dict[str, Any] = {
        "server_url": SERVER_URL,
        "auth_key": REG_KEY,
        "report_storage_path": str(tmp_path / "reports"),
        "resource_monitoring_enabled": False,
    }
    return LuxSwirlAgent(config)


def _approved_on_disk(tmp_path: Path, agent_id: UUID) -> None:
    AgentCredentials(str(tmp_path / "agent_credentials.json")).save(
        agent_id, AGENT_KEY, SECRET
    )


def _stored(tmp_path: Path) -> AgentCredentials:
    stored = AgentCredentials(str(tmp_path / "agent_credentials.json"))
    assert stored.load()
    return stored


def _temp_files(directory: Path) -> list[str]:
    """The temporary files an interrupted save left in `directory`."""
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


async def _fetch(agent: LuxSwirlAgent) -> None:
    with pytest.raises(Exception, match="."):
        await agent.check_manager.fetch_checks_from_server()


async def test_a_crash_mid_save_leaves_the_old_file_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """fsync fails while the new registration is written. The old
    file decrypts to the old credentials; the new ones are used from memory."""
    old = uuid4()
    _approved_on_disk(tmp_path, old)
    server = Server(known=set())
    _serve(server)
    agent = _new_agent(monkeypatch, tmp_path)

    def no_space(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(credentials_module.os, "fsync", no_space)
    await _fetch(agent)
    monkeypatch.undo()  # restores fsync (and the clock/ctor patches)

    assert len(server.registered) == 1
    assert agent.credentials.agent_id == server.registered[0]
    assert agent.credentials.unsaved
    stored = _stored(tmp_path)
    assert (stored.agent_id, stored.api_key, stored.recovery_secret) == (
        old,
        AGENT_KEY,
        SECRET,
    )
    assert _temp_files(tmp_path) == []


async def test_a_restart_before_the_held_registration_is_saved_registers_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """The held registration is lost at a restart, the old
    (deleted) credentials load, and the agent registers a second pending
    agent at once (the backoff lives in memory). The first is orphaned."""
    old = uuid4()
    _approved_on_disk(tmp_path, old)
    server = Server(known=set())
    _serve(server)
    agent = _new_agent(monkeypatch, tmp_path)
    monkeypatch.setattr(agent.credentials, "save", lambda *a, **kw: False)
    await _fetch(agent)
    assert len(server.registered) == 1

    restarted = _new_agent(monkeypatch, tmp_path)
    assert restarted.credentials.agent_id == old
    await _fetch(restarted)

    assert len(server.registered) == 2


async def test_reregistration_moves_every_client_to_the_registration_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """The reporter and job clients, and the next heartbeat, carry
    the registration key and the NEW secret, never the old key."""
    old = uuid4()
    _approved_on_disk(tmp_path, old)
    server = Server(known=set())
    _serve(server)
    agent = _new_agent(monkeypatch, tmp_path)
    assert agent.config["auth_key"] == AGENT_KEY
    agent.reporter.client = httpx.AsyncClient(
        headers={"Authorization": f"Bearer {AGENT_KEY}"}
    )
    agent.job_processor.client = httpx.AsyncClient(
        headers={"Authorization": f"Bearer {AGENT_KEY}"}
    )

    await _fetch(agent)

    assert len(server.registered) == 1
    assert agent.reporter.client.headers["Authorization"] == f"Bearer {REG_KEY}"
    assert agent.job_processor.client.headers["Authorization"] == f"Bearer {REG_KEY}"
    headers = agent.heartbeat_sender._auth_headers()
    assert headers["Authorization"] == f"Bearer {REG_KEY}"
    assert headers["X-Agent-Recovery-Secret"] == NEW_SECRET
    # The retried fetch after the registration named the new agent.
    fetches = [h for p, h in server.seen if p == "/api/v1/agent/checks"]
    assert fetches[-1]["authorization"] == f"Bearer {REG_KEY}"
    await agent.reporter.client.aclose()
    await agent.job_processor.client.aclose()


async def test_a_second_delete_after_the_first_wait_registers_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """Deleted, registered (P1), P1 deleted 30 minutes later: the next
    marked 404 registers at once (the 300 s wait has passed)."""
    _approved_on_disk(tmp_path, uuid4())
    server = Server(known=set())
    _serve(server)
    agent = _new_agent(monkeypatch, tmp_path)
    await _fetch(agent)
    assert len(server.registered) == 1

    server.known.discard(server.registered[0])
    clock[0] += 1800.0
    await _fetch(agent)

    assert len(server.registered) == 2
    assert _stored(tmp_path).agent_id == server.registered[1]


async def test_failed_registrations_keep_credentials_and_stay_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """A database reset wiped the registration keys: every registration is
    refused (401). The old credentials stay on disk and the attempts over a
    simulated day stay bounded (one a minute of reloads)."""
    old = uuid4()
    _approved_on_disk(tmp_path, old)
    server = Server(known=set())
    server.register_status = 401
    _serve(server)
    agent = _new_agent(monkeypatch, tmp_path)

    for _ in range(24 * 60):
        await _fetch(agent)
        clock[0] += 60.0

    attempts = sum(1 for p, _ in server.seen if p == "/api/v1/agent/register")
    assert 1 <= attempts <= 30, attempts
    stored = _stored(tmp_path)
    assert (stored.agent_id, stored.api_key) == (old, AGENT_KEY)
    assert agent.config["auth_key"] == AGENT_KEY


async def test_a_marked_status_other_than_404_never_registers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    """The mark on a 410/500 (a proxy copying headers) is ignored."""
    _approved_on_disk(tmp_path, uuid4())
    registered: list[int] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/agent/register":
            registered.append(1)
        return httpx.Response(500, headers={REFUSAL_HEADER: AGENT_UNKNOWN})

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handle)
    )
    agent = _new_agent(monkeypatch, tmp_path)
    await _fetch(agent)
    assert registered == []
