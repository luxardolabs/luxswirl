"""Beside a status alert, a run that failed for its latency is told of once an outage:
however its results are reported, whichever agents find it, and wherever the check runs,
and never taken for one that has ended."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from alerts.test_latency_limits_told_once import NUMBER, OWN, _scene, _send, _status
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from fixtures.alert_scene import Scene, Wire, open_wire
from fixtures.factories import make_agent
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _said(wire: Wire) -> list[tuple[str, str]]:
    return [
        (c.alert_name or "", str(c.news or ("UP" if c.is_recovery else "DOWN")))
        for _, c in wire.got
    ]


@pytest.mark.parametrize("together", [False, True], ids=["control", "one-report"])
async def test_a_failure_and_the_next_pass(
    db: AsyncSession, wire: Wire, together: bool
) -> None:
    scene = await _scene(db, NUMBER, warn=None)
    await _status(db, scene)
    await _send(scene, (5, 5.0, "ok"))
    runs = [(3, 1200.0, "limit"), (2, 5.0, "ok")]
    for each in [runs] if together else [[r] for r in runs]:
        await _send(scene, *each)
    assert _said(wire) == [("status", "DOWN"), ("status", "UP")]


@pytest.mark.parametrize("first_recovers", [False, True], ids=["control", "recovers"])
async def test_both_agents_over_the_limit_and_the_first_recovers(
    db: AsyncSession, wire: Wire, first_recovers: bool
) -> None:
    scene = await _scene(db, NUMBER, agents=2, warn=None)
    await _status(db, scene)
    await _send(scene, (9, 1200.0, "limit"), who=0)
    await _send(scene, (8, 1300.0, "limit"), who=1)
    if first_recovers:
        await _send(scene, (7, 5.0, "ok"), who=0)
    else:
        await _send(scene, (7, 1200.0, "limit"), who=0)
    await _send(scene, (6, 1300.0, "limit"), who=1)
    assert _said(wire) == [("status", "DOWN")]


@pytest.mark.parametrize("moves", [False, True], ids=["control", "moves"])
async def test_the_check_moves_in_the_outage(
    db: AsyncSession, wire: Wire, moves: bool
) -> None:
    scene = await _scene(db, NUMBER, warn=None)
    await _status(db, scene)
    other = make_agent()
    db.add(other)
    await db.flush()
    scene.agents.append(other)
    await _send(scene, (9, 1200.0, "limit"))
    if moves:
        scene.check.agent_id = other.id
        await db.flush()
        await db.refresh(scene.check, ["agent"])
    await _send(scene, (6, 1300.0, "limit"), who=int(moves))
    assert _said(wire) == [("status", "DOWN")]


@pytest.mark.parametrize("status", [False, True])
@pytest.mark.parametrize("config", [NUMBER, OWN], ids=["number", "own"])
async def test_resends_of_an_alternating_check_stay_within_the_most(
    db: AsyncSession, wire: Wire, config: dict[str, Any], status: bool
) -> None:
    scene = await _scene(db, config, warn=500)
    scene.alert.resend_interval_minutes = 10
    scene.alert.max_resends = 2
    await db.flush()
    if status:
        await _status(db, scene)
    ago = 100.0
    for _ in range(5):
        await _send(scene, (ago, 900.0, "ok"))
        await scene.age_log(15)
        await _send(scene, (ago - 1, 1200.0, "limit"))
        await scene.age_log(15)
        ago -= 2
    await _send(scene, (ago, 5.0, "ok"))
    mine = [said for who, said in _said(wire) if who == "latency"]
    assert len(mine) == 4, _said(wire)
    assert mine[-1] == "LATENCY OK"


async def _move(db: AsyncSession, scene: Scene, to: Agent) -> None:
    scene.check.agent_id = to.id
    await db.flush()
    await db.refresh(scene.check, ["agent"])


@pytest.mark.parametrize("quiet", ["disabled", "snoozed", "taken-off"])
@pytest.mark.parametrize("by", ["itself", "other"], ids=["control", "elsewhere"])
async def test_a_new_latency_failure_after_the_check_was_up_elsewhere(
    db: AsyncSession, wire: Wire, by: str, quiet: str
) -> None:
    """DOWN is told from the first agent; the check then passes (UP is told) on the
    first agent or on the one it moved to; back on the first agent it is slow again."""
    scene = await _scene(db, NUMBER, warn=None)
    status = await _status(db, scene)
    first = scene.agents[0]
    other = make_agent()
    db.add(other)
    await db.flush()
    scene.agents.append(other)
    await _send(scene, (30, 1200.0, "limit"))
    if by == "other":
        await _move(db, scene, other)
        await _send(scene, (20, 5.0, "ok"), who=1)
        await _move(db, scene, first)
    else:
        await _send(scene, (20, 5.0, "ok"))
    assert _said(wire) == [("status", "DOWN"), ("status", "UP")]
    if quiet == "disabled":
        status.is_enabled = False
    elif quiet == "snoozed":
        await db.execute(
            update(AlertCheckMapping)
            .where(AlertCheckMapping.alert_id == status.id)
            .values(snoozed_until=utc_now() + timedelta(hours=2))
            .execution_options(synchronize_session="fetch")
        )
    else:
        await db.execute(
            delete(AlertCheckMapping).where(AlertCheckMapping.alert_id == status.id)
        )
    await db.flush()
    await _send(scene, (3, 1200.0, "limit"))
    await _send(scene, (2, 1200.0, "limit"))
    assert _said(wire)[2:] == [("latency", "DOWN")]


@pytest.mark.parametrize("together", [False, True], ids=["control", "one-report"])
async def test_a_check_every_five_seconds_that_flaps_once(
    db: AsyncSession, wire: Wire, together: bool
) -> None:
    """The agent's own report interval is 10 s: two runs of it in each report."""
    scene = await _scene(db, NUMBER, warn=None)
    scene.check.interval_seconds = 5
    await db.flush()
    await _status(db, scene)
    first, then = (11 / 60, 1200.0, "limit"), (6 / 60, 5.0, "ok")
    await _send(scene, (1, 5.0, "ok"))
    if together:
        await _send(scene, first, then)
    else:
        await _send(scene, first)
        await _send(scene, then)
    await _send(scene, (1 / 60, 5.0, "ok"))
    assert _said(wire) == [("status", "DOWN"), ("status", "UP")]


@pytest.mark.parametrize("passes", [False, True], ids=["control", "blip"])
async def test_a_site_slow_from_two_places_with_one_blip(
    db: AsyncSession, wire: Wire, passes: bool
) -> None:
    """One outage: never up everywhere, so no UP is told in it."""
    scene = await _scene(db, NUMBER, agents=2, warn=None)
    await _status(db, scene)
    for ago in (9.0, 8.0, 7.0, 6.0):
        blip = passes and ago == 8.0
        await _send(
            scene, (ago, 5.0 if blip else 1200.0, "ok" if blip else "limit"), who=0
        )
        await _send(scene, (ago - 0.5, 1300.0, "limit"), who=1)
    said = _said(wire)
    assert ("status", "UP") not in said
    assert said == [("status", "DOWN")]
