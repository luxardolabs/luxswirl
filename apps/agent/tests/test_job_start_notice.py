"""The agent tells the server it started a job before it runs it.

The server marks the job running, so a job the agent picked up is told apart
from one it never got. The notice is best effort: if it fails, the job still
runs and its result is still sent, unless the server itself refused it.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from app.agent.job_processor import JobProcessor
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER, REFUSED
from app.shared.jobs.base import BaseJob

pytestmark = pytest.mark.unit

_JOB_ID = "11111111-1111-1111-1111-111111111111"


class _Recorded(BaseJob):
    job_type = "recorded"
    calls: list[str] = []

    async def execute(self) -> dict[str, Any]:
        _Recorded.calls.append("run")
        return {"hosts": 1}


def _processor(handler) -> tuple[JobProcessor, list[str]]:
    seen: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        _Recorded.calls.append(request.url.path.rsplit("/", 1)[-1])
        return handler(request)

    processor = JobProcessor({"server_url": "http://server.test"})
    processor.register_job_type(_Recorded)
    processor.client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    return processor, seen


async def test_the_start_notice_goes_before_the_job_runs() -> None:
    _Recorded.calls = []
    processor, seen = _processor(lambda r: httpx.Response(200, json={"data": {}}))

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert seen == [
        f"POST /api/v1/agent/jobs/{_JOB_ID}/start",
        f"POST /api/v1/agent/jobs/{_JOB_ID}/results",
    ]
    assert _Recorded.calls == ["start", "run", "results"]


@pytest.mark.parametrize("answer", ["refused", "unreachable"])
async def test_a_failed_start_notice_still_runs_the_job(answer: str) -> None:
    _Recorded.calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            if answer == "unreachable":
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(500)
        return httpx.Response(200, json={"data": {}})

    processor, seen = _processor(handler)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert "run" in _Recorded.calls
    assert seen[-1] == f"POST /api/v1/agent/jobs/{_JOB_ID}/results"
    assert processor.stats["total_completed"] == 1


async def test_an_unknown_job_type_sends_no_start_notice() -> None:
    _Recorded.calls = []
    processor, seen = _processor(lambda r: httpx.Response(200, json={"data": {}}))

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "nope"})

    assert seen == [f"POST /api/v1/agent/jobs/{_JOB_ID}/results"]


async def _silent_server() -> tuple[asyncio.AbstractServer, int]:
    """Accepts connections and never answers: a hung server or proxy."""

    async def handle(reader, writer) -> None:
        await asyncio.sleep(3600)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_a_server_that_never_answers_delays_the_job_only_briefly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The notice has its own short timeout, not the client's (30s by default)."""
    _Recorded.calls = []
    monkeypatch.setattr(JobProcessor, "START_NOTICE_TIMEOUT", 0.3)
    server, port = await _silent_server()
    processor = JobProcessor({"server_url": f"http://127.0.0.1:{port}"})
    processor.register_job_type(_Recorded)
    processor.client = httpx.AsyncClient(timeout=30.0)
    try:
        started = time.monotonic()
        await processor._notify_started(_JOB_ID)
        delay = time.monotonic() - started
    finally:
        server.close()
        await processor.client.aclose()

    assert delay < 1.0, f"the notice held the job back {delay:.1f}s"


async def test_a_notice_with_no_client_sends_nothing_and_starts_no_worker() -> None:
    processor = JobProcessor({"server_url": "http://127.0.0.1:9"})

    await processor._notify_started(_JOB_ID)

    assert (processor.worker_task, processor.running) == (None, False)


@pytest.mark.parametrize(
    ("status", "mark"),
    [(403, REFUSED), (404, AGENT_UNKNOWN)],
    ids=["agent-refused", "agent-unknown"],
)
async def test_a_job_the_server_refuses_to_start_does_not_run(
    status: int, mark: str
) -> None:
    """The server's own refusal of the start notice (the agent held out since
    the job was handed to it, a job not its own, an agent it no longer has)
    means the job does not run, and no result is sent for it."""
    _Recorded.calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return httpx.Response(status, headers={REFUSAL_HEADER: mark})
        return httpx.Response(200, json={"data": {}})

    processor, seen = _processor(handler)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert _Recorded.calls == ["start"]
    assert seen == [f"POST /api/v1/agent/jobs/{_JOB_ID}/start"]


async def test_an_unmarked_refusal_of_the_start_notice_still_runs_the_job() -> None:
    """A 403 the server did not mark (a proxy's) says nothing about the agent."""
    _Recorded.calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return httpx.Response(403)
        return httpx.Response(200, json={"data": {}})

    processor, _ = _processor(handler)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert "run" in _Recorded.calls
