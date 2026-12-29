"""Maintenance windows, and checks several agents run, on an alert of several providers:
each is told of what outlasts the window by itself, and of an end once."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from fixtures.alert_scene import (
    FIRST,
    SECOND,
    Scene,
    Wire,
    make_scene,
    open_wire,
    refused,
    second_provider,
)
from fixtures.maintenance import close_window, holds, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MODES = ["manual", "replicate"]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _two(db: AsyncSession, **scene: Any) -> tuple[Scene, Any]:
    made = await make_scene(db, **scene)
    return made, await second_provider(made)


async def _runs(scene: Scene, *runs: tuple[float, bool], who: int = 0) -> None:
    now = utc_now()
    for ago, ok in runs:
        await scene.report(scene.agents[who], now - timedelta(minutes=ago), ok)


def _told(wire: Wire) -> tuple[list[str], list[str]]:
    return wire.told(FIRST), wire.told(SECOND)


@pytest.mark.parametrize("mode", MODES)
async def test_an_end_inside_is_told_once_to_each_after(
    db: AsyncSession, wire: Wire, mode: str
) -> None:
    scene, _ = await _two(db, mode=mode)
    await _runs(scene, (90, False))
    window = await open_window(db, checks=[scene.check.id])
    await _runs(scene, (30, True), (20, True))
    assert _told(wire) == (["down"], ["down"])
    await close_window(db, window)
    for _ in range(3):
        await release_in(db)
    await _runs(scene, (0, True))
    assert _told(wire) == (["down", "up"], ["down", "up"])
    assert await holds(db, still=True) == []


async def test_an_end_inside_is_told_to_the_one_that_was_away_too(
    db: AsyncSession, wire: Wire
) -> None:
    """One provider refused the outage; the end goes to both, once each, the one down as
    the window closes when it answers."""
    scene, second = await _two(db)
    wire.dead.add(SECOND)
    await _runs(scene, (90, False))
    await refused(db, second.id)
    window = await open_window(db, checks=[scene.check.id])
    await _runs(scene, (30, True))
    await close_window(db, window)
    await release_in(db)
    assert _told(wire) == (["down", "up"], [])
    wire.dead.clear()
    for minutes in (2, 10, 40):
        await deliver_in(db, now=utc_now() + timedelta(minutes=minutes))
        await release_in(db)
    assert _told(wire) == (["down", "up"], ["up"])


@pytest.mark.parametrize("mode", MODES)
async def test_an_outage_that_outlasts_the_window_reaches_each_once(
    db: AsyncSession, wire: Wire, mode: str
) -> None:
    """One provider refuses it as the window closes and is told an hour later."""
    scene, second = await _two(db, mode=mode)
    window = await open_window(db, checks=[scene.check.id])
    await _runs(scene, (30, False), (20, False))
    wire.dead.add(SECOND)
    await close_window(db, window)
    await release_in(db)
    await refused(db, second.id)
    assert _told(wire) == (["down"], [])
    wire.dead.clear()
    await _runs(scene, (0.9, False))
    assert _told(wire) == (["down"], [])
    await scene.age_log(61)
    await _runs(scene, (0.6, False), (0.5, False))
    assert _told(wire) == (["down"], ["down"])
    await _runs(scene, (0.1, True))
    assert _told(wire) == (["down", "up"], ["down", "up"])


async def test_a_first_notice_still_owed_waits_for_the_window(
    db: AsyncSession, wire: Wire
) -> None:
    """Refused before the window by one of two, due inside it, sent once it is over."""
    scene, second = await _two(db)
    wire.dead.add(SECOND)
    await _runs(scene, (90, False))
    await refused(db, second.id)
    wire.dead.clear()
    await scene.age_log(61)
    window = await open_window(db, checks=[scene.check.id])
    await _runs(scene, (30, False), (20, False))
    assert _told(wire) == (["down"], [])
    await close_window(db, window)
    for _ in range(2):
        await release_in(db)
    await _runs(scene, (0, False))
    assert _told(wire) == (["down"], ["down"])


async def test_one_put_on_inside_the_window_is_told_after_it(
    db: AsyncSession, wire: Wire
) -> None:
    """The only other provider refused the outage, so nobody was told of it."""
    scene = await make_scene(db)
    wire.dead.add(FIRST)
    await _runs(scene, (90, False))
    await refused(db)
    window = await open_window(db, checks=[scene.check.id])
    await second_provider(scene)
    await _runs(scene, (30, False))
    assert _told(wire) == ([], [])
    await close_window(db, window)
    await release_in(db)
    assert _told(wire) == ([], ["down"])


async def test_reminders_held_by_a_window_are_one_to_each_after_it(
    db: AsyncSession, wire: Wire
) -> None:
    scene, _ = await _two(db, alert={"resend_interval_minutes": 10, "max_resends": 3})
    await _runs(scene, (90, False))
    window = await open_window(db, checks=[scene.check.id])
    await scene.age_log(60)
    await _runs(scene, (30, False), (20, False), (5, False))
    assert _told(wire) == (["down"], ["down"])
    await close_window(db, window)
    for _ in range(3):
        await release_in(db)
    await _runs(scene, (0, False))
    assert _told(wire) == (["down"] * 2, ["down"] * 2)


# ── A check several agents run ───────────────────────────────────────────────


async def test_two_agents_failures_are_one_outage_to_each_provider(
    db: AsyncSession, wire: Wire
) -> None:
    """One provider refuses the first agent's failure; the second agent's result tells it
    once it is due, and the end waits for both agents."""
    scene, second = await _two(db, agents=2, mode="replicate")
    wire.dead.add(SECOND)
    await _runs(scene, (30, False))
    await refused(db, second.id)
    wire.dead.clear()
    await _runs(scene, (29, False), who=1)
    assert _told(wire) == (["down"], [])
    await scene.age_log(61)
    await _runs(scene, (28, False), who=1)
    await _runs(scene, (27, False))
    assert _told(wire) == (["down"], ["down"])
    await _runs(scene, (26, True))
    assert _told(wire) == (["down"], ["down"])
    await _runs(scene, (25, True), who=1)
    assert _told(wire) == (["down", "up"], ["down", "up"])


async def test_each_agents_failures_are_counted_alone_for_each_provider(
    db: AsyncSession, wire: Wire
) -> None:
    """A reminder after three failures of one agent, not three of the two together; a
    provider that missed one is reminded with the next failure once it answers."""
    scene, second = await _two(
        db, agents=2, mode="replicate", resend_notification_after=3
    )
    for ago in (30, 29):
        await _runs(scene, (ago, False))
        await _runs(scene, (ago - 0.5, False), who=1)
    assert _told(wire) == (["down"], ["down"])
    second.is_enabled = False
    await _runs(scene, (28, False))
    await _runs(scene, (27.5, False), who=1)
    assert _told(wire) == (["down"] * 2, ["down"])
    second.is_enabled = True
    await _runs(scene, (27, False))
    assert _told(wire) == (["down"] * 2, ["down"] * 2)


async def test_one_put_on_while_two_agents_fail_is_told_by_either(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    wire.dead.add(FIRST)
    await _runs(scene, (30, False))
    await refused(db)
    await second_provider(scene)
    await _runs(scene, (29, False), who=1)
    await _runs(scene, (28, False))
    assert _told(wire) == ([], ["down"])


async def test_a_covered_agents_failure_reaches_nobody_and_its_siblings_each_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene, _ = await _two(db, agents=2, mode="replicate")
    window = await open_window(db, agents=[scene.agents[0].id])
    await _runs(scene, (30, False))
    assert _told(wire) == ([], [])
    await _runs(scene, (29, False), (28, False), who=1)
    assert _told(wire) == (["down"], ["down"])
    await _runs(scene, (27, True), who=1)
    assert _told(wire) == (["down"], ["down"])
    await _runs(scene, (26, True))
    await close_window(db, window)
    for _ in range(2):
        await release_in(db)
    await _runs(scene, (0, True))
    await _runs(scene, (0, True), who=1)
    assert _told(wire) == (["down", "up"], ["down", "up"])
