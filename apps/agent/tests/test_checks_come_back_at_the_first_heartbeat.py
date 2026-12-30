"""An agent whose check list is not the one it fetched as it started fetches it again
at its first heartbeat, never a whole sync interval later.

A returning agent fetches before its first heartbeat, while the server still counts
it offline, so the distributed checks that come back to it are not in that list. The
list says its version, and the heartbeat's answer says the version of the list now.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from app.agent import core as core_module
from app.agent import http_client
from app.agent.core import LuxSwirlAgent
from app.agent.credentials import AgentCredentials
from app.checks.tcp import TCPCheck

pytestmark = pytest.mark.unit

AGENT_ID = uuid4()
CHECKS = "/api/v1/agent/checks"


@dataclass
class Server:
    """Serves `lists` in turn, the last one for ever: a version and its checks, a
    version None for a server that says none, and None for an answer of 500."""

    lists: list[tuple[str | None, list[str]] | None]
    fetches: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == CHECKS
        self.fetches.append(request)
        served = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
        if served is None:
            return httpx.Response(500)
        version, names = served
        data: dict[str, Any] = {
            "checks": [
                {
                    "id": str(uuid4()),
                    "display_name": name,
                    "check_type": "tcp",
                    "target": "192.0.2.1:22",
                }
                for name in names
            ]
        }
        if version is not None:
            data["config_version"] = version
        return httpx.Response(200, json={"data": data})


@pytest_asyncio.fixture
async def _clients() -> AsyncIterator[None]:
    yield
    await http_client.aclose_all()


async def _started(
    server: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> LuxSwirlAgent:
    """An agent that has loaded its checks and sent no heartbeat yet."""
    creds = tmp_path / "agent_credentials.json"
    AgentCredentials(str(creds)).save(AGENT_ID, "luxswirl_ak_a", "luxswirl_rs_a")
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(creds))
    )
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = LuxSwirlAgent(
        {
            "server_url": "https://server.example",
            "auth_key": "luxswirl_rk_a",
            "report_storage_path": str(tmp_path / "reports"),
            "resource_monitoring_enabled": False,
        }
    )
    agent.register_check_type("tcp", TCPCheck)
    await agent.load_checks()
    return agent


def _answer(version: str) -> dict[str, Any]:
    return {"config_version": version, "check_sync_interval": 600}


async def _beats(agent: LuxSwirlAgent, *versions: str) -> None:
    for version in versions:
        await agent.heartbeat_sender._sync_checks(_answer(version))


@pytest.mark.usefixtures("_clients")
async def test_checks_that_came_back_are_fetched_at_the_first_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = Server([("offline", []), ("online", ["back"])])
    agent = await _started(server, monkeypatch, tmp_path)
    assert agent.checks == []  # control

    await _beats(agent, "online")

    assert [check.name for check in agent.checks] == ["back"]
    await _beats(agent, "online", "online")
    assert len(server.fetches) == 2


@pytest.mark.usefixtures("_clients")
async def test_an_ordinary_start_fetches_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = Server([("same", ["mine"])])
    agent = await _started(server, monkeypatch, tmp_path)

    await _beats(agent, "same", "same")

    assert len(server.fetches) == 1


@pytest.mark.usefixtures("_clients")
async def test_a_list_without_a_version_takes_the_first_heartbeats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A server from before the list said its version."""
    server = Server([(None, ["mine"])])
    agent = await _started(server, monkeypatch, tmp_path)

    await _beats(agent, "a", "a")
    assert len(server.fetches) == 1

    await _beats(agent, "b", "b")
    assert len(server.fetches) == 2


@pytest.mark.usefixtures("_clients")
async def test_a_start_that_was_served_nothing_fetches_at_the_first_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = Server([None, ("v", ["mine"])])
    agent = await _started(server, monkeypatch, tmp_path)
    assert agent.checks == []  # control

    await _beats(agent, "v")

    assert [check.name for check in agent.checks] == ["mine"]


@pytest.mark.usefixtures("_clients")
async def test_a_list_newer_than_the_heartbeat_that_asked_for_it_is_not_fetched_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = Server([("1", ["a"]), ("3", ["a", "b", "c"])])
    agent = await _started(server, monkeypatch, tmp_path)

    await _beats(agent, "1", "2", "3", "3")

    assert len(server.fetches) == 2
