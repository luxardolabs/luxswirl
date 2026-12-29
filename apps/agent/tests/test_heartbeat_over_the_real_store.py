"""What a heartbeat says of the log and of the store, by the agent's real reporter, store
and sender: across a refusal, a prune, a restart and a store that cannot be read."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.agent import http_client
from app.agent.core import LuxSwirlAgent
from app.agent.report_storage import StorageUnavailableError
from app.shared.log_redaction import hide_in_logs

pytestmark = pytest.mark.unit
log = logging.getLogger("luxswirl.agent.anything")
BAD = httpx.Response(
    422,
    text=json.dumps({"error": "VALIDATION_ERROR", "message": "no"}),
    headers={"content-type": "application/json"},
)


class _Server:
    def __init__(self) -> None:
        self.beats: list[dict[str, Any]] = []
        self.status: list[int] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/heartbeat"):
            self.beats.append(json.loads(request.content))
            code = self.status.pop(0) if self.status else 200
            return httpx.Response(code, json={"data": {}})
        return httpx.Response(422, text=BAD.text, headers=BAD.headers)


@pytest_asyncio.fixture
async def server() -> AsyncIterator[_Server]:
    made = _Server()
    http_client._server_client = httpx.AsyncClient(transport=httpx.MockTransport(made))
    try:
        yield made
    finally:
        await http_client.aclose_all()


def _agent(tmp_path: Path, **over: Any) -> LuxSwirlAgent:
    agent = LuxSwirlAgent(
        {
            "agent_id": "0b9d5c0e-3b1c-4c1d-9b55-6c1b1c0f3a11",
            "auth_key": "k",
            "server_url": "http://luxswirl_server:9000",
            "report_storage_path": str(tmp_path),
            "report_max_retries": 1,
            "report_retry_delay": 0,
            "report_max_dead_letters": 3,
            **over,
        }
    )
    agent.heartbeat_sender.metrics["start_time"] = time.monotonic()
    agent.heartbeat_sender.heartbeat_interval = 0.01
    return agent


async def _beats(agent: LuxSwirlAgent, server: _Server, more: int) -> None:
    want = len(server.beats) + more
    sender = agent.heartbeat_sender
    sender.start()
    loop = asyncio.create_task(sender.send_heartbeat())
    async with asyncio.timeout(60):
        while len(server.beats) < want:
            await asyncio.sleep(0.01)
    sender.stop()
    await loop


async def _dead(agent: LuxSwirlAgent, server: _Server, count: int) -> None:
    reporter = agent.reporter
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    reporter.running = True
    await reporter._init_storage()
    for number in range(count):
        await reporter.send_batch(
            [{"check_id": f"c{number}", "timestamp": 1.0, "success": True}]
        )


async def test_ever_goes_on_through_a_prune_and_a_restart(
    tmp_path: Path, server: _Server
) -> None:
    first = _agent(tmp_path)
    try:
        await _dead(first, server, 5)
        figures = first.reporter.stored_figures()
    finally:
        first.heartbeat_sender.error_counts.leave()
    second = _agent(tmp_path)
    try:
        await _dead(second, server, 1)
        await _beats(second, server, 1)
    finally:
        second.heartbeat_sender.error_counts.leave()
    said = server.beats[-1]
    assert (said["dead_letter_count"], said["dead_letters_ever"]) == (3, 6), figures


async def test_a_store_that_cannot_be_read_says_nothing_of_itself(
    tmp_path: Path, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _agent(tmp_path)
    try:
        await _dead(agent, server, 1)

        def broken(*_: Any) -> Any:
            raise StorageUnavailableError("disk")

        monkeypatch.setattr(agent.reporter._storage, "run", broken)
        await _beats(agent, server, 1)
        await agent.heartbeat_sender.send_shutdown_heartbeat(agent.run_id)
    finally:
        agent.heartbeat_sender.error_counts.leave()
    assert len(server.beats) >= 2
    for said in (server.beats[0], server.beats[-1]):
        assert not {k for k in said if k.startswith(("stored_", "dead_"))}, said


async def test_counts_over_a_refused_and_a_shutdown_heartbeat(
    tmp_path: Path, server: _Server
) -> None:
    agent = _agent(tmp_path)
    try:
        hide_in_logs(["Zq9-very-secret-value"])
        await agent.reporter._init_storage()
        log.error("first Zq9-very-secret-value")
        server.status = [503, 503]
        await _beats(agent, server, 2)
        log.error("second")
        await agent.heartbeat_sender.send_shutdown_heartbeat(agent.run_id)
        stop = server.beats[-1]
        server_said = sum(b["errors_since_last_heartbeat"] for b in server.beats[2:])
        assert stop["is_shutdown"]
        assert stop["last_error_message"] == "second"
        assert server_said == 2, [
            b["errors_since_last_heartbeat"] for b in server.beats
        ]
        assert "very-secret" not in json.dumps(server.beats)
    finally:
        agent.heartbeat_sender.error_counts.leave()


async def test_what_a_level_change_from_the_server_does_to_the_counts(
    tmp_path: Path, server: _Server
) -> None:
    agent = _agent(tmp_path)
    try:
        agent.heartbeat_sender._apply_settings({"log_level": "DEBUG"})
        log.error("after")
        assert agent.heartbeat_sender.error_counts.now().errors == 1
    finally:
        agent.heartbeat_sender.error_counts.leave()
