"""Slow checks and `max_concurrent_checks` in the agent's run loop."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import test_run_loop as loops

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("slots", [200, 2], ids=["free slots (control)", "two slots"])
async def test_a_quick_check_beside_slow_ones_is_not_starved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slots: int
) -> None:
    """Three checks of 0.6 s each second fill two slots to 90 percent."""

    async def slow(self: loops._Probe) -> dict[str, Any]:
        if self.name.startswith("slow"):
            await asyncio.sleep(0.6)
        loops.RUNS[self.name].append(asyncio.get_running_loop().time())
        return self.create_result(success=True)

    monkeypatch.setattr(loops._Probe, "run", slow)
    served = [loops._served(f"slow{n}", 1) for n in range(3)]
    served.append(loops._served("quick", 1))
    async with loops._running(
        monkeypatch, tmp_path, served, max_concurrent_checks=slots
    ) as (_, loop):
        await asyncio.sleep(10)
        assert not loop.done()
        counts = {name: len(times) for name, times in loops.RUNS.items()}
    assert min(counts.values()) >= 8, counts
