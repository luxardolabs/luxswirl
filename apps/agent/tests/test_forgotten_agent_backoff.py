"""An agent the server answers 404 registers again, but not without bound.

The server marks the 404 it answers when it has no row for the agent a request
names (`X-LuxSwirl-Refused: agent-unknown`: deleted, or the database reset), so
the first one means "register again" and is acted on at once. A server that
marked every 404 would make the agent register, fetch, meet the 404, and
register again with no pause: thousands of pending agents. Repeats wait
`_REGISTER_AGAIN_WAIT`, doubling to a cap, and only one runs at a time.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from app.agent import core as core_module
from app.agent import http_client
from app.agent import registration as registration_module
from app.agent.check_manager import AgentKeptOut
from app.agent.core import LuxSwirlAgent
from app.agent.credentials import AgentCredentials
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER

pytestmark = pytest.mark.unit

REG_KEY = "luxswirl_rk_shared"
AGENT_KEY = "luxswirl_ak_kept"
SECRET = "luxswirl_rs_" + "ef" * 32
SERVER_URL = "https://server.example"
# Past this many registrations the fake refuses (503), so the unbounded loop
# this guards against ends instead of running until the recursion limit.
REGISTRATIONS_ALLOWED = 50


class NotFoundEverywhere:
    """A server that registers agents, then answers its marked 404 (no such
    agent) to everything else."""

    def __init__(self, register_delay: float = 0.0) -> None:
        self.registered: list[UUID] = []
        self.register_delay = register_delay

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/agent/register":
            if len(self.registered) >= REGISTRATIONS_ALLOWED:
                return httpx.Response(503)
            await asyncio.sleep(self.register_delay)
            agent_id = uuid4()
            self.registered.append(agent_id)
            return httpx.Response(
                201,
                json={
                    "data": {
                        "agent_id": str(agent_id),
                        "status": "pending",
                        "message": "registered",
                        "recovery_secret": SECRET,
                    }
                },
            )
        return httpx.Response(
            404,
            json={"error": "NOT_FOUND", "message": "Agent not found", "errors": []},
            headers={REFUSAL_HEADER: AGENT_UNKNOWN},
        )


@pytest_asyncio.fixture
async def server() -> AsyncIterator[NotFoundEverywhere]:
    fake = NotFoundEverywhere()
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handle)
    )
    try:
        yield fake
    finally:
        await http_client.aclose_all()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The re-registration schedule's clock, moved by the test."""
    now = [1000.0]
    monkeypatch.setattr(
        registration_module, "_monotonic", lambda: now[0], raising=False
    )
    return now


def _agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LuxSwirlAgent:
    creds_path = tmp_path / "agent_credentials.json"
    AgentCredentials(str(creds_path)).save(uuid4(), AGENT_KEY, SECRET)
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


async def _fetch(agent: LuxSwirlAgent) -> None:
    with pytest.raises(AgentKeptOut, match="no such agent"):
        await agent.check_manager.fetch_checks_from_server()


async def test_the_first_404_registers_the_agent_again_at_once(
    server: NotFoundEverywhere,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
) -> None:
    agent = _agent(monkeypatch, tmp_path)

    await _fetch(agent)

    assert len(server.registered) == 1
    assert agent.credentials.agent_id == server.registered[0]


async def test_404s_to_everything_register_a_handful_of_times_not_thousands(
    server: NotFoundEverywhere,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
) -> None:
    """Ten simulated minutes of check reloads, one every ten seconds."""
    agent = _agent(monkeypatch, tmp_path)

    for _reload in range(60):
        await _fetch(agent)
        clock[0] += 10.0

    # At once, then after the first wait (300 s); the next wait is 600 s.
    assert 1 <= len(server.registered) <= 3, len(server.registered)


async def test_the_wait_between_registrations_grows_to_a_cap(
    server: NotFoundEverywhere,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
) -> None:
    agent = _agent(monkeypatch, tmp_path)
    times: list[float] = []

    for _reload in range(24 * 60):  # a simulated day, one reload a minute
        before = len(server.registered)
        await _fetch(agent)
        if len(server.registered) > before:
            times.append(clock[0])
        clock[0] += 60.0

    waits = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert waits == sorted(waits)
    assert waits[0] >= registration_module._REGISTER_AGAIN_WAIT
    assert max(waits) <= registration_module._FORGOTTEN_WAIT_CAP + 60.0
    assert len(times) <= 30


async def test_only_one_registration_runs_at_a_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float]
) -> None:
    fake = NotFoundEverywhere(register_delay=0.2)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handle)
    )
    agent = _agent(monkeypatch, tmp_path)
    try:
        await asyncio.gather(*(_fetch(agent) for _ in range(5)))
    finally:
        await http_client.aclose_all()

    assert len(fake.registered) == 1


async def test_a_404_long_after_the_last_is_answered_at_once(
    server: NotFoundEverywhere,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
) -> None:
    """The agent deleted again a day later is registered again at once."""
    agent = _agent(monkeypatch, tmp_path)
    await _fetch(agent)
    clock[0] += 24 * 3600.0

    await _fetch(agent)

    assert len(server.registered) == 2
