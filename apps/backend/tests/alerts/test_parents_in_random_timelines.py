"""A parent and the checks under it, over random timelines: no outage that goes on once
what is above is back is left untold, none is told twice, none is told while a check above
is down (but one that keeps coming back), and each end is told only after its outage."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import timedelta

import pytest
from alerts.test_parent_down_during_the_failures import Run, family, send, told
from app.core.datetime_utils import utc_now
from app.services.core.parent_outage_core_service import RETURNS_HELD
from fixtures.alert_scene import Wire, open_wire
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MINUTES = 24
# The parent's retry ends 35 s after its run began: its timeout and the wait.
RETRY = timedelta(seconds=35)


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _stretches(chance: random.Random, values: tuple[str, ...]) -> list[str]:
    """A value a minute, each kept for a while."""
    line: list[str] = []
    while len(line) < MINUTES:
        line += [chance.choice(values)] * chance.randint(1, 5)
    return line[:MINUTES]


@pytest.mark.parametrize("cut", [False, True], ids=["in-time", "cut-off"])
@pytest.mark.parametrize("seed", range(12))
async def test_random_timelines(
    db: AsyncSession, wire: Wire, seed: int, cut: bool
) -> None:
    chance = random.Random(seed)
    needed = chance.choice([1, 2, 3])
    scene, checks = await family(db, "top", "below", failures=needed)
    (agent,) = scene.agents
    parent, top, below = checks.values()
    below.depends_on_check_id = top.id
    await db.flush()
    # The last six minutes hold still, with the parent up.
    ups = [*_stretches(chance, ("up", "up", "down", "retried"))[:-6], *["up"] * 6]
    tops = [*_stretches(chance, ("up", "up", "down"))[:-6], *["up"] * 6]
    ends = chance.choice(["up", "down"])
    belows = [*_stretches(chance, ("up", "down"))[:-6], *[ends] * 6]
    after_parent = timedelta(seconds=chance.choice([-5, 5, 20, 45]))
    start = utc_now() - timedelta(minutes=MINUTES + 2)
    away = range(8, 8 + chance.randint(2, 8)) if cut else range(0)

    kept: list[Run] = []
    fails = 0
    for minute in range(MINUTES):
        at = start + timedelta(minutes=minute)
        ran = [
            Run(parent, at, ups[minute] != "down", 1 if ups[minute] == "up" else 2),
            Run(top, at + timedelta(seconds=1), tops[minute] == "up"),
            Run(below, at + after_parent, belows[minute] == "up"),
        ]
        if minute in away:
            kept += ran
            continue
        # Each as its run ends: the parent's last when it was tried again.
        ran.sort(key=lambda run: run.at + (RETRY if run.attempts > 1 else timedelta()))
        if kept:
            live_first = chance.random() < 0.5
            if live_first:
                await send(
                    scene, agent, ran, stored_left=True, late_through=kept[-1].at
                )
            await send(scene, agent, kept, stored=True)
            if not live_first:
                await send(scene, agent, ran)
            kept = []
            continue
        for run in ran:
            before = len(wire.got)
            await send(scene, agent, [run])
            if run.check is not below or cut:
                continue
            fails = 0 if run.ok else fails + 1
            news = told(wire)[before:]
            seen = minute if after_parent > timedelta() else minute - 1
            calm = seen > 0 and all(
                line[each] == "up"
                for line, each in ((ups, seen), (ups, seen - 1), (tops, seen))
            )
            if news == ["below down"] and not run.ok:
                held_by_flaps = sum(each != "up" for each in ups[:minute])
                # A parent still waiting for its second attempt has said nothing yet.
                over = ups[seen] == "up" or after_parent > RETRY or seen < minute
                assert (
                    (not over or ups[seen] != "down")
                    and (seen < 0 or tops[seen] == "up")
                    or held_by_flaps >= RETURNS_HELD
                ), (minute, ups, tops, belows)
            if calm and fails >= needed:
                heard = [each for each in told(wire) if each.startswith("below")]
                assert heard[-1:] == ["below down"], (minute, ups, tops, belows)

    for name, last in (("parent", "up"), ("top", "up"), ("below", ends)):
        heard = [each.split()[1] for each in told(wire) if each.startswith(name)]
        assert heard == ["down", "up"] * (len(heard) // 2) + ["down"] * (
            len(heard) % 2
        ), (name, ups, tops, belows)
        assert heard[-1:] == ["down"] if last == "down" else heard[-1:] != ["down"], (
            name,
            heard,
            ups,
            tops,
            belows,
        )
