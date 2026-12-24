"""A stop asked for while the run loop waits for the next check."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_run_loop as loops
from app.agent import http_client

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("checks", [0, 1], ids=["no checks", "one check a minute"])
async def test_a_stop_is_not_held_up_by_the_run_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, checks: int
) -> None:
    """The shutdown heartbeat takes a network round trip. A stop with nothing in
    flight ends in well under Docker's 10 s, and the server hears of it."""
    beats: list[float] = []
    served = [loops._served(f"c{n}", 60) for n in range(checks)]

    async def answer(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        if request.url.path.endswith("/heartbeat"):
            beats.append(time.monotonic())
        data = {"checks": served} if request.url.path.endswith("/checks") else {}
        return httpx.Response(200, json={"data": data})

    async with loops._running(monkeypatch, tmp_path, served) as (agent, loop):
        http_client._server_client = httpx.AsyncClient(
            transport=httpx.MockTransport(answer)
        )
        agent.heartbeat_sender.enabled = True
        await asyncio.sleep(1.5)
        assert not loop.done()
        # Lets a hung run end: what a SIGKILL would do, after 9 s.
        rescue = threading.Timer(9, setattr, (agent, "running", False))
        rescue.start()
        beats.clear()
        cpu, began = time.process_time(), time.monotonic()
        stop: asyncio.Task[Any] = asyncio.create_task(agent.shutdown())
        await asyncio.wait({stop, loop}, timeout=20)
        took, burnt = time.monotonic() - began, time.process_time() - cpu
        rescue.cancel()
    assert took < 3, (took, burnt)
    assert beats, "no shutdown heartbeat"
    assert burnt < 1, burnt


@pytest.mark.parametrize("stop_after", [0, 0.3], ids=["at once", "in the checks fetch"])
async def test_a_stop_asked_for_while_the_agent_starts_ends_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop_after: float
) -> None:
    get = httpx.AsyncClient.get

    async def slow(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(1)
        return await get(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "get", slow)
    served = [loops._served("a", 1)]
    async with loops._running(monkeypatch, tmp_path, served) as (agent, loop):
        await asyncio.sleep(stop_after)
        await agent.shutdown()
        done, _ = await asyncio.wait({loop}, timeout=5)
        assert done, "the agent runs on after its stop"
        assert loop.result() is True
    assert not loops.RUNS
