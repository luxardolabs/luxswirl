"""The slots checks run in, and what a limit too low for the checks does."""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import test_run_loop as loops
from app.agent.check_slots import CheckSlots
from app.checks.base import BaseCheck

pytestmark = pytest.mark.unit


async def test_slots_go_to_those_who_wait_in_order_and_follow_the_limit() -> None:
    slots = CheckSlots(1)
    order: list[int] = []
    leave = asyncio.Event()

    async def run(n: int) -> None:
        async with slots:
            order.append(n)
            await leave.wait()

    runs = [asyncio.create_task(run(n)) for n in range(6)]
    await asyncio.sleep(0.01)
    assert order == [0]
    slots.limit = 4  # those already waiting get the new slots
    await asyncio.sleep(0.01)
    assert order == [0, 1, 2, 3]
    slots.limit = 1  # none is taken back, and none given while more are held
    runs[0].cancel()
    await asyncio.sleep(0.01)
    assert order == [0, 1, 2, 3] and slots.locked()
    leave.set()
    await asyncio.wait(runs)
    assert order == [0, 1, 2, 3, 4, 5] and not slots.locked()


async def test_a_wait_cancelled_as_its_slot_comes_gives_the_slot_on() -> None:
    slots = CheckSlots(1)
    await slots.acquire()
    first, second = (asyncio.create_task(slots.acquire()) for _ in range(2))
    await asyncio.sleep(0)
    slots.release()  # handed to the first, which is cancelled before it wakes
    first.cancel()
    await asyncio.wait({first, second}, timeout=1)
    assert first.cancelled() and second.done() and not second.cancelled()
    slots.release()
    assert not slots.locked()


class _Slow(BaseCheck):
    async def run(self) -> dict[str, Any]:
        await asyncio.sleep(0.5)
        loops.RUNS[self.name].append(asyncio.get_running_loop().time())
        return self.create_result(success=True)


async def test_a_limit_too_low_keeps_one_run_of_a_check_waiting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    started: list[str] = []
    ended: list[str] = []
    served = [loops._served(f"c{n}", 0.5) for n in range(8)]
    async with loops._running(monkeypatch, tmp_path, served) as (agent, _):
        agent.register_check_type("ping", _Slow)
        await agent.load_checks()
        agent.check_executor.max_concurrent_checks = 1
        run_check = agent.run_check

        async def counted(check: BaseCheck) -> None:
            started.append(check.name)
            try:
                await run_check(check)
            finally:
                ended.append(check.name)

        monkeypatch.setattr(agent, "run_check", counted)
        await asyncio.sleep(4)
        open_runs = Counter(started) - Counter(ended)
        assert max(open_runs.values()) <= 2, open_runs  # one running, one waiting
        assert len(loops.RUNS) >= 5  # each gets its turn
        # The limit raised, those already waiting run at once.
        agent.check_executor.max_concurrent_checks = 200
        await asyncio.sleep(1.2)
        assert max((Counter(started) - Counter(ended)).values(), default=0) <= 2
        assert len(loops.RUNS) == 8
    said = [r for r in caplog.records if "runs are skipped" in r.getMessage()]
    assert len(said) == 1
