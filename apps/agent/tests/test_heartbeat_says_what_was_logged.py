"""The heartbeats an agent sends carry what it logged and what its container holds: the
counters on the Agents page and the alerts about an agent near its limits read them."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.agent import http_client
from app.agent.core import LuxSwirlAgent
from app.agent.heartbeat import HeartbeatSender
from app.checks import _process_limit

pytestmark = pytest.mark.unit

log = logging.getLogger("luxswirl.agent.anything")
MIB = 1024 * 1024
SAID = ("errors_since_last_heartbeat", "last_error_message")


class _Server:
    """Answers each heartbeat with the next of `answers`, then 200."""

    def __init__(self) -> None:
        self.answers: list[int] = []
        self.took: list[dict[str, Any]] = []


@pytest_asyncio.fixture
async def server() -> AsyncIterator[_Server]:
    made = _Server()

    def handler(request: httpx.Request) -> httpx.Response:
        made.took.append(json.loads(request.content))
        status = made.answers.pop(0) if made.answers else 200
        return httpx.Response(status, json={"data": {}})

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    try:
        yield made
    finally:
        await http_client.aclose_all()


@pytest_asyncio.fixture
async def sender() -> AsyncIterator[HeartbeatSender]:
    """An agent's own, as the agent wires it."""
    agent = LuxSwirlAgent(
        {
            "agent_id": "a1",
            "auth_key": "k",
            "server_url": "http://luxswirl_server:9000",
            "resource_monitoring_enabled": False,
        }
    )
    made = agent.heartbeat_sender
    # Quick, so three are sent in a moment.
    made.heartbeat_interval = 0.01
    yield made
    made.error_counts.leave()


async def test_an_error_is_said_until_a_heartbeat_is_taken_and_never_again(
    server: _Server, sender: HeartbeatSender, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _process_limit.Memory(600 * MIB, 1024 * MIB)
    monkeypatch.setattr("app.agent.heartbeat.memory", lambda: held)
    server.answers = [503]
    log.error("Could not write the report")
    sender.start()
    loop = asyncio.create_task(sender.send_heartbeat())
    async with asyncio.timeout(20):
        while len(server.took) < 3:
            await asyncio.sleep(0.01)
    sender.stop()
    await loop

    first, again, later = server.took[:3]
    said = (1, "Could not write the report")
    assert tuple(first[each] for each in SAID) == said
    assert tuple(again[each] for each in SAID) == said
    assert tuple(later[each] for each in SAID) == (0, None)
    # The server's refusal was logged as a warning.
    assert (
        first["warnings_since_last_heartbeat"],
        again["warnings_since_last_heartbeat"],
    ) == (0, 1)
    assert (again["container_memory_mb"], again["container_memory_limit_mb"]) == (
        600,
        1024,
    )


async def test_the_uptime_is_right_when_the_hosts_clock_was_set_after_the_start(
    server: _Server, sender: HeartbeatSender, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with no clock of its own starts in the past, and is put right once its
    network is up."""
    right = time.time() + 365 * 24 * 3600
    monkeypatch.setattr(time, "time", lambda: right)
    sender.start()
    loop = asyncio.create_task(sender.send_heartbeat())
    async with asyncio.timeout(20):
        while not server.took:
            await asyncio.sleep(0.01)
    sender.stop()
    await loop
    await sender.send_shutdown_heartbeat("6f0f5f0e-3b1c-4c1d-9b55-6c1b1c0f3a11")

    assert server.took[-1]["is_shutdown"] is True
    assert all(0 <= said["uptime_seconds"] < 60 for said in server.took)


async def test_health_and_the_reporter_give_that_uptime_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = LuxSwirlAgent({"server_url": "http://luxswirl_server:9000"})
    right = time.time() + 365 * 24 * 3600
    monkeypatch.setattr(time, "time", lambda: right)

    health = await agent.health_monitor.get_health()

    assert 0 <= health["uptime_seconds"] < 60
    assert 0 <= agent.reporter.get_metrics()["uptime"] < 60
