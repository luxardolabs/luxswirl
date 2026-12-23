"""The agent's run loop, run as the agent runs it.

One check's fault is that check's alone: a check the server sends with no
interval, one whose settings cannot be read, and one whose run fails outside its
own result leave every other check running, and the agent with them.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent import core as core_module
from app.agent import http_client
from app.agent.core import LuxSwirlAgent
from app.agent.credentials import AgentCredentials
from app.checks.base import BaseCheck

pytestmark = pytest.mark.unit

RUNS: defaultdict[str, list[float]] = defaultdict(list)


class _Probe(BaseCheck):
    """Records when it runs."""

    async def run(self) -> dict[str, Any]:
        RUNS[self.name].append(asyncio.get_running_loop().time())
        return self.create_result(success=True, latency_ms=1.0)


def _served(name: str, interval: float | None, **fields: Any) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "display_name": name,
        "check_type": "ping",
        "target": "192.0.2.10",
        "interval_seconds": interval,
        "timeout_seconds": 5,
        "enabled": True,
        **fields,
    }


@asynccontextmanager
async def _running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    served: list[dict[str, Any]],
    **config: Any,
) -> AsyncIterator[tuple[LuxSwirlAgent, asyncio.Task[bool]]]:
    """An agent in its run loop, on the checks `served`."""
    RUNS.clear()

    async def answer(request: httpx.Request) -> httpx.Response:
        data = {"checks": served} if request.url.path.endswith("/checks") else {}
        return httpx.Response(200, json={"data": data})

    creds = tmp_path / "agent_credentials.json"
    AgentCredentials(str(creds)).save(
        uuid4(), "luxswirl_ak_kept", "luxswirl_rs_" + "ef" * 32
    )
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(creds))
    )
    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(answer)
    )
    agent = LuxSwirlAgent(
        {
            "server_url": "https://server.example",
            "auth_key": "luxswirl_rk_shared",
            "report_storage_path": str(tmp_path / "reports"),
            "enable_heartbeat": False,
            "watchdog_enabled": False,
            "result_queue_timeout": 0.05,
            **config,
        }
    )
    agent.register_check_type("ping", _Probe)

    async def nothing(*_: Any) -> None:
        return None

    for method in ("start", "stop", "add_result"):
        monkeypatch.setattr(agent.reporter, method, nothing)
    loop = asyncio.create_task(agent.run())
    try:
        yield agent, loop
    finally:
        await agent.shutdown()
        await asyncio.wait({loop}, timeout=5)
        await http_client.aclose_all()


async def _ran(name: str, times: int, loop: asyncio.Task[bool]) -> bool:
    """Whether `name` ran `times` times before the loop ended, within 8 s."""
    for _ in range(800):
        if len(RUNS[name]) >= times or loop.done():
            break
        await asyncio.sleep(0.01)
    return len(RUNS[name]) >= times and not loop.done()


async def test_a_check_with_no_interval_leaves_every_check_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    served = [_served("before", 0.5), _served("null", None), _served("after", 0.5)]
    async with _running(monkeypatch, tmp_path, served) as (_, loop):
        assert await _ran("before", 3, loop), (RUNS, loop)
        assert await _ran("after", 3, loop), (RUNS, loop)
        assert await _ran("null", 1, loop), (RUNS, loop)


@pytest.mark.parametrize("interval", [None, "soon", 0, -1])
async def test_a_check_whose_interval_cannot_be_read_stops_no_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interval: Any
) -> None:
    """Whatever way it got there: the loop does not trust the settings it reads."""
    load = core_module.CheckManager.load_checks

    async def broken(self: Any) -> list[BaseCheck]:
        checks = await load(self)
        checks[0].config["interval"] = interval
        return checks

    monkeypatch.setattr(core_module.CheckManager, "load_checks", broken)
    served = [_served("broken", 0.5), _served("good", 0.5)]
    async with _running(monkeypatch, tmp_path, served) as (_, loop):
        assert await _ran("good", 3, loop), (RUNS, loop)
        assert len(RUNS["broken"]) == 1


async def test_a_check_whose_settings_cannot_be_read_still_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    served = [_served("odd", 0.5, timeout_seconds="soon", retry_attempts="many")]
    async with _running(monkeypatch, tmp_path, served) as (_, loop):
        assert await _ran("odd", 2, loop), (RUNS, loop)


async def test_a_run_that_fails_outside_its_result_is_logged_and_stops_no_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    served = [_served("broken", 0.5), _served("good", 0.5)]
    async with _running(monkeypatch, tmp_path, served) as (agent, loop):
        run_check = agent.run_check

        async def fail(check: BaseCheck) -> None:
            if check.name == "broken":
                raise RuntimeError("no result")
            await run_check(check)

        monkeypatch.setattr(agent, "run_check", fail)
        assert await _ran("good", 3, loop), (RUNS, loop)
    failed = [r for r in caplog.records if "failed without a result" in r.getMessage()]
    assert failed and failed[0].__dict__["check_name"] == "broken", caplog.text


async def test_a_check_that_cannot_be_started_stops_no_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    served = [_served("broken", 0.5), _served("good", 0.5)]
    async with _running(monkeypatch, tmp_path, served) as (agent, loop):
        run_check = agent.run_check

        def refuse(check: BaseCheck) -> Any:
            if check.name == "broken":
                raise RuntimeError("cannot start")
            return run_check(check)

        monkeypatch.setattr(agent, "run_check", refuse)
        assert await _ran("good", 3, loop), (RUNS, loop)


async def test_checks_loaded_together_start_one_after_another(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    served = [_served(f"c{n}", 20) for n in range(20)]  # a window of 2 s
    async with _running(monkeypatch, tmp_path, served) as (_, loop):
        assert await _ran("c19", 1, loop), (RUNS, loop)
    first = sorted(times[0] for times in RUNS.values())
    assert len(first) == 20
    assert 1.5 < first[-1] - first[0] < 2.5
    together = sum(b - a < 0.02 for a, b in zip(first, first[1:], strict=False))
    assert together <= 2, first  # a loaded machine can be late for one


async def test_the_most_checks_at_once_still_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    running = 0
    most = 0

    async def slow(self: _Probe) -> dict[str, Any]:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.3)
        running -= 1
        RUNS[self.name].append(asyncio.get_running_loop().time())
        return self.create_result(success=True)

    monkeypatch.setattr(_Probe, "run", slow)
    served = [_served(f"c{n}", 1) for n in range(12)]  # started within 0.1 s
    async with _running(monkeypatch, tmp_path, served, max_concurrent_checks=2) as (
        _,
        loop,
    ):
        assert await _ran("c11", 1, loop), (RUNS, loop)
    assert most == 2
