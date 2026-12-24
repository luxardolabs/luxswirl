"""The agent tells the server it starts a job, and runs it only when the server
answers that it is running: never one cancelled or deleted since it was handed over.

While the server gives no answer of its own (it is down, a proxy speaks for it) the
notice, and later the job's result, is sent again, for a bounded time.
"""

from __future__ import annotations

import asyncio
import json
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
    processor.RETRY_DELAYS = (0.01, 0.01, 0.01)
    processor.register_job_type(_Recorded)
    processor.client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    return processor, seen


def _running() -> httpx.Response:
    return httpx.Response(200, json={"data": {"status": "running"}})


def _error(status: int, code: str) -> httpx.Response:
    """The server's own JSON error."""
    return httpx.Response(
        status, json={"error": code, "message": "", "errors": [], "request_id": "r"}
    )


async def test_the_start_notice_goes_before_the_job_runs() -> None:
    _Recorded.calls = []
    processor, seen = _processor(lambda r: _running())

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert seen == [
        f"POST /api/v1/agent/jobs/{_JOB_ID}/start",
        f"POST /api/v1/agent/jobs/{_JOB_ID}/results",
    ]
    assert _Recorded.calls == ["start", "run", "results"]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"data": {"status": "cancelled"}}),
        httpx.Response(200, json={"data": {"status": "failed"}}),
        _error(404, "NOT_FOUND"),
    ],
    ids=["cancelled", "failed", "deleted"],
)
async def test_a_job_the_server_no_longer_wants_does_not_run(
    answer: httpx.Response,
) -> None:
    _Recorded.calls = []
    processor, seen = _processor(lambda r: answer)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert _Recorded.calls == ["start"]
    assert len(seen) == 1
    # A job gone says nothing against the agent.
    assert processor.admission.held is False


# What is not the server's own answer: none at all, a server error, a proxy's page.
NOT_THE_SERVER = {
    "unreachable": None,
    "a 503": httpx.Response(503),
    "an unmarked 403": httpx.Response(403),
    "an unmarked 404": httpx.Response(404, text="<html>not here</html>"),
    "a page": httpx.Response(200, text="<html>sign in</html>"),
}


@pytest.mark.parametrize("name", NOT_THE_SERVER)
async def test_a_job_runs_once_the_server_confirms_its_start(name: str) -> None:
    _Recorded.calls = []
    answers = [NOT_THE_SERVER[name], NOT_THE_SERVER[name]]

    def handler(request: httpx.Request) -> httpx.Response:
        if not answers:
            return _running()
        answer = answers.pop()
        if answer is None:
            raise httpx.ConnectError("down", request=request)
        return answer

    processor, _ = _processor(handler)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert _Recorded.calls == ["start", "start", "start", "run", "results"]
    assert processor.stats["total_completed"] == 1


@pytest.mark.parametrize("name", NOT_THE_SERVER)
async def test_a_job_whose_start_is_never_confirmed_does_not_run(name: str) -> None:
    _Recorded.calls = []
    answer = NOT_THE_SERVER[name]

    def handler(request: httpx.Request) -> httpx.Response:
        if answer is None:
            raise httpx.ConnectError("down", request=request)
        return answer

    processor, _ = _processor(handler)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert _Recorded.calls == ["start"] * 4
    assert processor.admission.held is False


@pytest.mark.parametrize(
    ("answers", "sent"),
    [
        ([_running()], 1),
        ([httpx.Response(503), _running()], 2),
        ([None, httpx.Response(429), _running()], 3),
        ([httpx.Response(502)] * 10, 4),
        # Its own word: the job is gone, or its result cannot be stored.
        ([_error(404, "NOT_FOUND")], 1),
        ([_error(422, "VALIDATION_ERROR")], 1),
    ],
    ids=["taken", "a restart", "a drop and a limit", "down", "gone", "refused"],
)
async def test_a_jobs_result_is_sent_until_the_server_answers(
    answers: list[httpx.Response | None], sent: int
) -> None:
    _Recorded.calls = []
    left = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return _running()
        answer = left.pop(0)
        if answer is None:
            raise httpx.ConnectError("down", request=request)
        return answer

    processor, _ = _processor(handler)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "recorded"})

    assert _Recorded.calls == ["start", "run"] + ["results"] * sent


async def test_a_stop_never_waits_on_a_result_the_server_does_not_take() -> None:
    _Recorded.calls = []
    processor, seen = _processor(
        lambda r: _running() if r.url.path.endswith("/start") else httpx.Response(503)
    )
    client = processor.client
    processor.RETRY_DELAYS = (60,)
    await processor.start()
    processor.client = client
    await processor.enqueue_jobs([{"job_id": _JOB_ID, "job_type": "recorded"}])
    async with asyncio.timeout(10):
        while len(seen) < 2:
            await asyncio.sleep(0.01)
        begun = time.monotonic()
        await processor.stop()

    assert time.monotonic() - begun < 2


async def test_a_result_with_text_no_request_can_carry_is_sent() -> None:
    """A banner or a reverse name a scan read off the network."""
    bodies: list[Any] = []

    class _Odd(BaseJob):
        job_type = "odd"

        async def execute(self) -> dict[str, Any]:
            return {"banner": "x\x00\ud800", "ms": float("inf")}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/results"):
            bodies.append(json.loads(request.content)["result"])
        return _running()

    processor, _ = _processor(handler)
    processor.register_job_type(_Odd)

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "odd"})

    assert bodies == [{"banner": "x\ufffd\ufffd", "ms": None}]


async def test_an_unknown_job_type_sends_no_start_notice() -> None:
    _Recorded.calls = []
    processor, seen = _processor(lambda r: _running())

    await processor._execute_job({"job_id": _JOB_ID, "job_type": "nope"})

    assert seen == [f"POST /api/v1/agent/jobs/{_JOB_ID}/results"]


async def _silent_server() -> tuple[asyncio.AbstractServer, int]:
    """Accepts connections and never answers: a hung server or proxy."""

    async def handle(reader, writer) -> None:
        await asyncio.sleep(3600)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_a_server_that_never_answers_holds_the_job_a_bounded_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each notice has its own short timeout, not the client's (30s by default)."""
    monkeypatch.setattr(JobProcessor, "START_NOTICE_TIMEOUT", 0.3)
    monkeypatch.setattr(JobProcessor, "RETRY_DELAYS", (0.01,))
    server, port = await _silent_server()
    processor = JobProcessor({"server_url": f"http://127.0.0.1:{port}"})
    processor.client = httpx.AsyncClient(timeout=30.0)
    try:
        started = time.monotonic()
        may_run = await processor._notify_started(_JOB_ID)
        delay = time.monotonic() - started
    finally:
        server.close()
        await processor.client.aclose()

    assert may_run is False
    assert delay < 5, f"two notices held the job {delay:.1f}s"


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
