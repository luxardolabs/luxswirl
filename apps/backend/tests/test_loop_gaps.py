"""What `loop_gaps` measures: work that holds the event loop, and not a collection of
the test process's own garbage that happens to fall due meanwhile."""

from __future__ import annotations

import asyncio
import gc
import time
from collections.abc import Iterator

import pytest
from fixtures.loop_gaps import loop_gaps

pytestmark = pytest.mark.unit


@pytest.fixture
def full_collections() -> Iterator[list[float]]:
    """When each full collection ran, in a process where one is due: a heap grown by
    more than a quarter since the last, and a collector that looks at every few objects
    made."""
    was = gc.get_threshold()
    gc.disable()
    heap = [[{}] for _ in range(len(gc.get_objects()))]
    gc.collect(1)
    seen: list[float] = []

    def note(phase: str, info: dict[str, int]) -> None:
        if phase == "stop" and info["generation"] == 2:
            seen.append(time.monotonic())

    gc.callbacks.append(note)
    yield seen
    gc.callbacks.remove(note)
    gc.set_threshold(*was)
    gc.enable()
    heap.clear()


async def _makes_objects() -> None:
    for _ in range(20):
        made = [[] for _ in range(200)]
        await asyncio.sleep(0.005)
        assert made


async def test_a_collection_that_falls_due_waits_until_it_is_over(
    full_collections: list[float],
) -> None:
    gc.enable()
    async with loop_gaps() as gaps:
        gc.set_threshold(10, 1, 1)
        await _makes_objects()
        assert full_collections == []
    assert gaps
    assert gc.isenabled()
    # It was due: with the collector on, the same work runs it.
    await _makes_objects()
    assert full_collections


async def test_work_on_the_event_loop_is_measured() -> None:
    async with loop_gaps() as gaps:
        asyncio.get_running_loop().call_soon(time.sleep, 0.15)
        await asyncio.sleep(0.02)
    assert max(gaps) >= 0.15
