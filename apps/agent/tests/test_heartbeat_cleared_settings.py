"""A setting the heartbeat's answer carries takes effect at once, where it is used;
one an operator clears (null) goes back to the value the agent started with; and one
the answer leaves out (an older server's) changes nothing."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent import http_client
from app.agent.core import LuxSwirlAgent
from test_agent_kept_out_held_regenerated import (
    Server,
    _agent,
    _beat,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def root_level() -> Iterator[None]:
    """The agent starts at INFO; the suite's own level is put back."""
    before = logging.getLogger().level
    logging.getLogger().setLevel(logging.INFO)
    yield
    logging.getLogger().setLevel(before)


class SettingServer(Server):
    """Answers each heartbeat with `settings` beside what the server always sends."""

    settings: dict[str, Any] = {}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        answer = await super().handle(request)
        if not request.url.path.endswith("/heartbeat"):
            return answer
        return httpx.Response(
            200, json={"data": {**answer.json()["data"], **self.settings}}
        )


# Each setting: the value an operator gives it, and what it is where it is used.
SETTINGS: dict[str, tuple[Any, Callable[[LuxSwirlAgent], Any]]] = {
    "heartbeat_interval": (0.02, lambda a: a.heartbeat_sender.heartbeat_interval),
    "report_interval": (77, lambda a: a.reporter.report_interval),
    "report_batch_size": (77, lambda a: a.reporter.batch_size),
    "report_max_files_per_batch": (77, lambda a: a.reporter.max_files_per_batch),
    "report_process_interval": (77, lambda a: a.reporter.process_interval),
    "report_max_queue_size": (77, lambda a: a.reporter.max_queue_size),
    "report_backpressure_threshold": (
        0.25,
        lambda a: a.reporter.backpressure_threshold,
    ),
    "max_concurrent_checks": (77, lambda a: a.check_executor.max_concurrent_checks),
    "watchdog_interval": (77, lambda a: a.health_monitor.watchdog_interval),
    "watchdog_stall_threshold": (
        77,
        lambda a: a.health_monitor.watchdog_stall_threshold,
    ),
    "log_level": (
        "ERROR",
        lambda a: logging.getLevelName(logging.getLogger().level),
    ),
}


@pytest.mark.parametrize("name", SETTINGS)
async def test_a_cleared_setting_goes_back_to_the_agents_own(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: list[float],
    closing: None,
    name: str,
) -> None:
    given, used = SETTINGS[name]
    agent_id = uuid4()
    server = SettingServer(agent_id)
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, agent_id)
    started = used(agent)
    assert started != given

    seen = []
    for settings in ({name: given}, {}, {name: None}, {name: given}, {name: None}):
        server.settings = settings
        await _beat(agent, 2, server)
        seen.append(used(agent))

    assert seen == [given, given, started, given, started]


async def test_a_lower_limit_holds_the_checks_that_start_after_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float], closing: None
) -> None:
    agent_id = uuid4()
    server = SettingServer(agent_id)
    server.settings = {"max_concurrent_checks": 1}
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle)
    )
    agent = _agent(monkeypatch, tmp_path, agent_id)
    await _beat(agent, 2, server)

    slots = agent.check_executor.semaphore
    async with slots:
        assert slots.locked()
