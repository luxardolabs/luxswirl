"""What a run someone asked for does to the agent's own work."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.checks import _ssrf_policy
from test_check_runs import _Agent, _build, _order, _Server, _until, serve

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def policy() -> Iterator[None]:
    _ssrf_policy._policy["block_private_networks"] = True
    yield
    _ssrf_policy._policy["block_private_networks"] = False


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    return serve(monkeypatch)


@pytest.mark.parametrize("answer", [{"runs": [], "block_private_networks": None}])
async def test_an_empty_claim_leaves_private_networks_blocked(
    server: _Server, answer: dict[str, Any]
) -> None:
    """What the server answers an ask nobody's run came for."""
    # Answered once; the 503 after it ends the asking.
    server.claim = lambda _: (
        httpx.Response(200, json={"data": answer})
        if len(server.asks) == 1
        else httpx.Response(503)
    )
    agent = _Agent()
    try:
        agent.runs.told({"check_runs_waiting": True})
        await _until(lambda: len(server.asks) > 1)
        await asyncio.sleep(0.05)
        with pytest.raises(_ssrf_policy.SsrfBlockedError):
            _ssrf_policy.assert_ip_allowed("10.0.0.5")
    finally:
        await agent.runs.stop()


@pytest.mark.parametrize("asked", [False, True], ids=["control", "asked"])
async def test_a_scheduled_run_that_waits_is_still_known_to_wait(
    server: _Server, asked: bool
) -> None:
    agent = _Agent(slots=1)
    await agent.slots.acquire()  # the agent is at its limit
    check = _build({"id": "c1"})
    waiting = asyncio.create_task(agent.executor.run_check(check))
    await asyncio.sleep(0)
    try:
        assert agent.executor.unstarted(check)
        if asked:
            server.waiting = [_order("c1", report=True)]
            agent.runs.told({"check_runs_waiting": True})
            await _until(lambda: "c1" in server.answers)
        assert agent.executor.unstarted(check)  # else the next tick starts another
    finally:
        waiting.cancel()
        await agent.runs.stop()


@pytest.mark.parametrize(
    "begun", [True, False], ids=["control", "before-its-first-step"]
)
async def test_a_hold_gives_every_place_back(server: _Server, begun: bool) -> None:
    agent = _Agent()
    try:
        for n in range(2):
            agent.runs._begin(_order(f"r{n}", takes=5))
        if begun:
            await asyncio.sleep(0.01)
        agent.admission.hold("paused")
        await asyncio.sleep(0.05)
        assert agent.runs._in_hand == set()
    finally:
        await agent.runs.stop()


@pytest.mark.parametrize("rekeyed", [False, True], ids=["control", "rekeyed"])
async def test_a_refusal_of_a_replaced_key_holds_nothing(
    server: _Server, rekeyed: bool
) -> None:
    """The key is regenerated and recovered while an ask is held open: the refusal of
    the old one, come late, says nothing of the agent as it now is."""
    agent = _Agent()

    def late(request: httpx.Request) -> httpx.Response:
        if not rekeyed:
            return httpx.Response(503)
        # What the heartbeat did meanwhile.
        agent.runs.config["auth_key"] = "the-new-key"
        agent.admission.admit()
        return httpx.Response(
            401, headers={"X-LuxSwirl-Refused": "agent-key"}, json={"error": "x"}
        )

    server.claim = late
    try:
        agent.admission.admit()
        agent.runs.told({"check_runs_waiting": True})
        await _until(lambda: len(server.asks) > 0)
        await asyncio.sleep(0.05)
        assert not agent.admission.held
    finally:
        await agent.runs.stop()
