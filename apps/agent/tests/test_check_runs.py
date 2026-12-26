"""The agent takes the runs someone asked for, and answers them: one not saved is run
once and reported nowhere, a saved one as its schedule runs it."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.agent import check_runs, http_client
from app.agent.admission import Admission
from app.agent.check_executor import CheckExecutor
from app.agent.check_runs import CheckRuns
from app.agent.check_slots import CheckSlots
from app.checks.base import BaseCheck
from app.shared.agent_protocol import REFUSAL_HEADER, REFUSED

pytestmark = pytest.mark.unit

type Handler = Callable[[httpx.Request], httpx.Response]


class _Check(BaseCheck):
    """Passes on its nth attempt, as `passes_on` says; takes `takes` seconds."""

    attempts: dict[str, int] = {}

    async def run(self) -> dict[str, Any]:
        await asyncio.sleep(self.config.get("takes", 0))
        count = self.attempts[self.name] = self.attempts.get(self.name, 0) + 1
        passed = count >= self.config.get("passes_on", 1)
        return self.create_result(
            success=passed,
            latency_ms=1.0,
            error=None if passed else "down",
            artifacts=[{"data": b"\x00"}],
        )


def _build(cfg: dict[str, Any]) -> BaseCheck:
    return _Check(
        {
            "check_id": cfg["id"],
            "name": cfg["id"],
            "check_type": "tcp",
            "target": "h:1",
            "interval": 60,
            "timeout": 5,
            "retry_interval": 0.01,
            **cfg,
        }
    )


class _Server:
    """Hands over `waiting`, and keeps what it is answered."""

    def __init__(self) -> None:
        self.waiting: list[dict[str, Any]] = []
        self.asks: list[int] = []
        self.answers: dict[str, dict[str, Any]] = {}
        self.when: dict[str, float] = {}
        self.refuse_answers = 0
        self.claim: Handler | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/claim"):
            limit = int(request.url.params["limit"])
            self.asks.append(limit)
            if self.claim is not None:
                return self.claim(request)
            if not self.waiting:
                await asyncio.sleep(0.02)
            runs, self.waiting = self.waiting[:limit], self.waiting[limit:]
            return httpx.Response(200, json={"data": {"runs": runs}})
        if self.refuse_answers:
            self.refuse_answers -= 1
            return httpx.Response(503)
        run_id = request.url.path.split("/")[-2]
        self.answers[run_id] = json.loads(request.content)
        self.when[run_id] = time.monotonic()
        return httpx.Response(200, json={"data": {"taken": True}})


def serve(monkeypatch: pytest.MonkeyPatch) -> _Server:
    """A server the agent's client reaches, and every check's attempts forgotten."""
    fake = _Server()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    monkeypatch.setattr(http_client, "_server_client", client)
    monkeypatch.setattr(check_runs, "RETRY_DELAYS", (0.01, 0.01))
    monkeypatch.setattr(check_runs, "ASK_EVERY_SECONDS", 0.0)
    _Check.attempts = {}
    return fake


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    return serve(monkeypatch)


class _Agent:
    def __init__(self, slots: int = 5) -> None:
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.slots = CheckSlots(slots)
        self.metrics: dict[str, Any] = {
            "checks_executed": 0,
            "checks_succeeded": 0,
            "checks_failed": 0,
            "result_queue_max_size": 0,
        }
        self.admission = Admission()
        self.executor = CheckExecutor(
            {}, self.metrics, {}, self.slots, self.queue, {}, "run"
        )
        self.runs = CheckRuns(
            {"server_url": "http://server.test", "agent_id": "a", "auth_key": "k"},
            _build,
            self.executor,
            self.admission,
        )
        self.admission.on_hold(self.runs.halt)
        self.runs.start()


@pytest_asyncio.fixture
async def agent(server: _Server) -> AsyncIterator[_Agent]:
    made = _Agent()
    yield made
    await made.runs.stop()


async def _until(done: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not done():
            await asyncio.sleep(0.01)


def _order(run_id: str, *, report: bool = False, **check: Any) -> dict[str, Any]:
    return {"run_id": run_id, "report": report, "check": {"id": run_id, **check}}


async def test_nothing_is_asked_until_the_server_says_one_waits(
    server: _Server, agent: _Agent
) -> None:
    server.waiting = [_order("r1")]
    agent.runs.told({"check_runs_waiting": False})
    agent.runs.told({})
    await asyncio.sleep(0.05)
    assert server.asks == []

    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: "r1" in server.answers)
    # It goes on asking: the next one needs no telling.
    server.waiting = [_order("r2")]
    await _until(lambda: "r2" in server.answers)


async def test_a_try_is_run_once_and_reported_nowhere(
    server: _Server, agent: _Agent
) -> None:
    server.waiting = [_order("r1", passes_on=2, retry_attempts=3)]
    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: "r1" in server.answers)

    answer = server.answers["r1"]
    assert answer["will_retry"] is False
    assert (answer["result"]["success"], answer["result"]["error"]) == (False, "down")
    assert "artifacts" not in answer["result"]
    await asyncio.sleep(0.05)
    assert _Check.attempts == {"r1": 1}
    assert agent.queue.empty()
    assert agent.metrics["checks_executed"] == 0


async def test_a_saved_checks_run_is_retried_and_reported(
    server: _Server, agent: _Agent
) -> None:
    server.waiting = [_order("r1", report=True, passes_on=3, retry_attempts=3)]
    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: "r1" in server.answers and not agent.queue.empty())

    assert server.answers["r1"]["will_retry"] is True
    assert server.answers["r1"]["result"]["success"] is False
    reported = agent.queue.get_nowait()
    assert (reported["success"], reported["metrics"]["attempts"]) == (True, 3)
    assert agent.queue.empty()
    assert agent.metrics["checks_executed"] == 1


async def test_an_agent_at_its_limit_still_answers_and_takes_no_more_than_it_can(
    server: _Server, agent: _Agent
) -> None:
    for _ in range(agent.slots.limit):
        await agent.slots.acquire()
    server.waiting = [_order(f"r{n}", takes=0.1) for n in range(4)]
    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: len(server.answers) == 4)
    assert max(server.asks) == check_runs.PLACES
    # Two at a time.
    assert server.when["r2"] - server.when["r0"] >= 0.09


async def test_an_ask_answered_with_nothing_at_once_is_not_repeated_at_once(
    server: _Server, agent: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the server answers while it holds too many of the agent's asks open."""
    monkeypatch.setattr(check_runs, "ASK_EVERY_SECONDS", 0.3)
    agent.runs.told({"check_runs_waiting": True})
    await asyncio.sleep(1)
    assert 2 <= len(server.asks) <= 4
    # A run that comes is taken at the next ask.
    server.waiting = [_order("r1")]
    await _until(lambda: "r1" in server.answers)


async def test_an_answer_the_server_does_not_take_is_sent_again(
    server: _Server, agent: _Agent
) -> None:
    server.refuse_answers = 2
    server.waiting = [_order("r1")]
    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: "r1" in server.answers)


async def test_a_held_agent_stops_what_it_runs_and_asks_no_more(
    server: _Server, agent: _Agent
) -> None:
    server.waiting = [_order("r1", takes=60)]
    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: server.waiting == [] and bool(agent.runs._in_hand))
    agent.admission.hold("paused")
    await _until(lambda: not agent.runs._in_hand)
    asked = len(server.asks)
    agent.runs.told({"check_runs_waiting": True})
    await asyncio.sleep(0.1)
    assert len(server.asks) <= asked + 1
    assert server.answers == {}


@pytest.mark.parametrize(
    ("response", "held"),
    [
        (httpx.Response(403, headers={REFUSAL_HEADER: REFUSED}), True),
        (httpx.Response(403), False),
        (httpx.Response(502, text="<html>"), False),
        (httpx.Response(200, text="<html>sign in</html>"), False),
    ],
    ids=["the-servers-refusal", "a-proxys", "a-gateways-error", "a-page"],
)
async def test_only_the_servers_refusal_holds_the_agent_out(
    server: _Server, agent: _Agent, response: httpx.Response, held: bool
) -> None:
    server.claim = lambda _: response
    agent.runs.told({"check_runs_waiting": True})
    await _until(lambda: bool(server.asks))
    await asyncio.sleep(0.05)
    # Not asked again until told again.
    assert len(server.asks) == 1
    assert agent.admission.held is held
