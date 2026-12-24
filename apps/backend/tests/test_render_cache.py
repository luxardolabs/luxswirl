"""Kept renders: drawn once a key and period, bounded, and never late to say no."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from app.core.render_cache import RenderCache

pytestmark = pytest.mark.unit


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class _Draws:
    """Draws `size` characters, counting how often it was asked."""

    def __init__(self) -> None:
        self.made: list[str] = []

    def of(self, name: str, size: int = 1) -> Callable[[], Awaitable[str]]:
        async def draw() -> str:
            await asyncio.sleep(0)
            self.made.append(name)
            return name * size

        return draw


def _cache(clock: _Clock, entries: int = 3, size: int = 10_000) -> RenderCache:
    return RenderCache(ttl=15, max_entries=entries, max_bytes=size, clock=clock)


async def test_a_render_is_kept_for_its_time_and_no_longer() -> None:
    clock, draws = _Clock(), _Draws()
    cache = _cache(clock)

    for at in (0.0, 14.9, 15.0):
        clock.now = at
        assert await cache.get("a", draws.of("a")) == "a"

    assert draws.made == ["a", "a"]


async def test_requests_that_arrive_together_share_one_render() -> None:
    draws = _Draws()
    cache = _cache(_Clock())

    got = await asyncio.gather(*(cache.get("a", draws.of("a")) for _ in range(20)))

    assert (set(got), draws.made) == ({"a"}, ["a"])


async def test_the_oldest_go_when_there_are_too_many() -> None:
    draws = _Draws()
    cache = _cache(_Clock(), entries=2)

    for key in ("a", "b", "c", "b", "a"):
        await cache.get(key, draws.of(key))

    assert draws.made == ["a", "b", "c", "a"]


async def test_the_oldest_go_when_they_are_too_large_and_the_newest_stays() -> None:
    draws = _Draws()
    cache = _cache(_Clock(), size=5_000)

    for key in ("a", "b", "b", "a"):
        await cache.get(key, draws.of(key, size=6_000))

    assert draws.made == ["a", "b", "a"]


async def test_a_failed_render_fails_those_waiting_and_is_not_kept() -> None:
    draws = _Draws()
    cache = _cache(_Clock())

    async def broken() -> str:
        await asyncio.sleep(0)
        draws.made.append("broken")
        raise RuntimeError("no database")

    got = await asyncio.gather(
        *(cache.get("a", broken) for _ in range(5)), return_exceptions=True
    )

    assert [type(error) for error in got] == [RuntimeError] * 5
    assert draws.made == ["broken"]
    assert await cache.get("a", draws.of("a")) == "a"


async def test_a_render_cut_off_is_drawn_by_the_next_waiting() -> None:
    draws = _Draws()
    cache = _cache(_Clock())

    async def stuck() -> str:
        await asyncio.Event().wait()
        return "never"

    first = asyncio.create_task(cache.get("a", stuck))
    await asyncio.sleep(0)
    second = asyncio.create_task(cache.get("a", draws.of("a")))
    await asyncio.sleep(0)
    first.cancel()

    assert await second == "a"
    assert first.cancelled()
