"""A job cancelled while it runs stops on the agent, and sends no result.

The heartbeat names the jobs the agent has in hand; its answer names those that were
cancelled or deleted since. The agent cancels each, which ends the subprocesses the job
runs, and goes on to its next job. An older server names none, and nothing changes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psutil
import pytest
import pytest_asyncio
from app.agent import http_client
from app.agent.job_processor import JobProcessor
from app.shared.jobs.base import BaseJob
from app.shared.subprocess_safe import run_subprocess_safely
from test_agent_kept_out_held_regenerated import Server, _agent

pytestmark = pytest.mark.unit

_NAP = "271.828"  # the seconds the job's subprocess would sleep: what tells it apart


class _Napping(BaseJob):
    """Runs one long subprocess, as a scan runs its pings."""

    job_type = "napping"

    async def execute(self) -> dict[str, Any]:
        await run_subprocess_safely("sleep", _NAP, timeout=300)
        return {}


class _Quick(BaseJob):
    job_type = "quick"

    async def execute(self) -> dict[str, Any]:
        return {}


def _naps() -> int:
    """How many of the job's subprocesses are alive."""
    return len(
        [
            child
            for child in psutil.Process().children(recursive=True)
            if child.status() != psutil.STATUS_ZOMBIE and _NAP in child.cmdline()
        ]
    )


async def _until(met: Callable[[], bool], what: str) -> None:
    for _ in range(600):
        if met():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


class _JobServer(Server):
    """The server's answers for an active agent, naming `cancelled` to it."""

    def __init__(self, agent_id) -> None:
        super().__init__(agent_id)
        self.cancelled: object = None  # None: a server from before the field
        self.results: list[str] = []
        self.beats: list[dict[str, Any]] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/start"):
            return httpx.Response(200, json={"data": {"status": "running"}})
        if path.endswith("/results"):
            self.results.append(path.split("/")[-2])
            return httpx.Response(200, json={"data": {"status": "completed"}})
        response = await super().handle(request)
        if path == "/api/v1/agent/heartbeat":
            self.beats.append(json.loads(request.content))
            if self.cancelled is not None:
                body = response.json()
                body["data"]["cancelled_job_ids"] = self.cancelled
                return httpx.Response(200, json=body)
        return response


@pytest_asyncio.fixture
async def running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[tuple[_JobServer, JobProcessor, str]]:
    """An agent beating against its server while it runs one napping job."""
    server = _JobServer(uuid4())
    client = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    monkeypatch.setattr(http_client, "_server_client", client)
    agent = _agent(monkeypatch, tmp_path, server.agent_id)
    processor = agent.heartbeat_sender.job_processor
    processor.register_job_type(_Napping)
    processor.register_job_type(_Quick)
    await processor.start()
    assert processor.client is not None
    await processor.client.aclose()
    processor.client = client
    job_id = str(uuid4())
    await processor.enqueue_jobs([{"job_id": job_id, "job_type": "napping"}])
    await _until(lambda: _naps() == 1, "the job's subprocess")
    agent.heartbeat_sender.start()
    beating = asyncio.create_task(agent.heartbeat_sender.send_heartbeat())
    try:
        yield server, processor, job_id
    finally:
        agent.heartbeat_sender.stop()
        await asyncio.wait_for(beating, 10)
        await processor.stop()
        await client.aclose()


async def test_a_job_cancelled_while_it_runs_stops_and_sends_no_result(running) -> None:
    server, processor, job_id = running
    await _until(lambda: len(server.beats) >= 2, "two heartbeats")
    assert server.beats[-1]["running_job_ids"] == [job_id]
    assert _naps() == 1  # control: nobody cancelled it yet

    server.cancelled = [job_id]

    await _until(lambda: _naps() == 0, "the subprocess ending")
    await _until(lambda: not processor.active_jobs, "the job letting go of its slot")
    # The worker goes on: the next job runs, and is the only one to send a result.
    after = str(uuid4())
    await processor.enqueue_jobs([{"job_id": after, "job_type": "quick"}])
    await _until(lambda: bool(server.results), "the next job's result")
    assert server.results == [after]
    seen = len(server.beats)
    await _until(lambda: len(server.beats) >= seen + 2, "two more heartbeats")
    assert server.beats[-1]["running_job_ids"] == []


@pytest.mark.parametrize(
    "named",
    [None, [], [str(uuid4())], "no list", [None, 7, {}]],
    ids=["older-server", "none", "a job it does not run", "no list", "no ids"],
)
async def test_an_answer_that_names_no_job_it_runs_changes_nothing(
    running, named: object
) -> None:
    server, processor, job_id = running
    server.cancelled = named
    seen = len(server.beats)
    await _until(lambda: len(server.beats) >= seen + 4, "four heartbeats")
    assert list(processor.active_jobs) == [job_id]
    assert _naps() == 1


async def test_a_job_cancelled_while_its_result_waits_is_let_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server drops a cancelled job's result, so it is not sent again and again."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path.split("/")[-1])
        if asked[-1] == "start":
            return httpx.Response(200, json={"data": {"status": "running"}})
        return httpx.Response(503, text="upstream unavailable")

    processor = JobProcessor({"server_url": "http://server.test"})
    monkeypatch.setattr(processor, "RETRY_DELAYS", (60,))
    processor.register_job_type(_Quick)
    await processor.start()
    assert processor.client is not None
    await processor.client.aclose()
    processor.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    job_id = str(uuid4())
    await processor.enqueue_jobs([{"job_id": job_id, "job_type": "quick"}])
    try:
        await _until(lambda: "results" in asked, "the first attempt at the result")
        processor.cancel_jobs([job_id])
        await _until(lambda: not processor.active_jobs, "the job letting go")
        assert asked == ["start", "results"]
    finally:
        await processor.stop()
