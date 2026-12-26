"""A chain across two agents, one of them cut off from the server.

What a check depends on is read from every result stored, those that wait for their own
alerts' decision included; a check the cut agent runs is judged once its backlog is whole.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from alerts.test_backlog_beside_the_other_rules import Run, _pass_time, _send
from app.models.check_model import Check
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import make_alert_check_mapping, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _site(db: AsyncSession, runners: dict[str, int]) -> tuple[Scene, dict]:
    """A chain, top first, each check run by the agent (0 the central one, 1 the
    site's, which is cut off) `runners` names, all covered by the scene's alert."""
    names = list(runners)
    scene = await make_scene(db, agents=2, display_name=names[0])
    scene.check.agent_id = scene.agents[runners[names[0]]].id
    checks: dict[str, Check] = {names[0]: scene.check}
    for above, name in zip(names, names[1:], strict=False):
        check = make_check(
            agent_id=scene.agents[runners[name]].id,
            display_name=name,
            depends_on_check_id=checks[above].id,
        )
        db.add(check)
        await db.flush()
        db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=check.id))
        checks[name] = check
    await db.flush()
    return scene, checks


def _told(wire: Wire) -> list[str]:
    return [
        f"{context.check_name} {'up' if context.is_recovery else 'down'}"
        for _, context in wire.got
    ]


async def test_what_is_above_a_cut_off_check_still_mutes_what_is_below_it(
    db: AsyncSession, wire: Wire
) -> None:
    """The link of a site is down, so the agent there says nothing of the switch it
    checks, and what the central agent checks behind it fails."""
    scene, checks = await _site(db, {"link": 0, "switch": 1, "vm": 0})
    central, site = scene.agents
    await _send(scene, central, [(30, True)], check=checks["link"])
    await _send(scene, site, [(30, True)], check=checks["switch"])
    await _send(scene, central, [(30, True)], check=checks["vm"])

    for ago in (3, 2, 1):
        await _send(scene, central, [(ago, False)], check=checks["link"])
        await _send(scene, central, [(ago, False)], check=checks["vm"])

    assert _told(wire) == ["link down"]


@pytest.mark.parametrize("live_first", [True, False])
@pytest.mark.parametrize("over", [True, False], ids=["over", "goes-on"])
async def test_a_backlog_of_a_whole_chain(
    db: AsyncSession, wire: Wire, live_first: bool, over: bool
) -> None:
    """The site's switch died in the cut and took the VM with it. Over by the end of
    the cut nobody is told of either; going on, of the switch alone."""
    scene, checks = await _site(db, {"link": 0, "switch": 1, "vm": 1})
    central, site = scene.agents
    await _send(scene, central, [(1, True)], check=checks["link"])
    for name in ("switch", "vm"):
        await _send(scene, site, [(60, True)], check=checks[name])
    stored: list[Run] = [(50, True), (40, False), (30, False), (20, over)]
    parts = [
        ([(1, over)], {"stored_left": True} if live_first else {}),
        (stored, {"stored": True}),
    ]
    # The VM's results first each time: its parent's may still be on their way.
    for runs, said in parts if live_first else reversed(parts):
        for name in ("vm", "switch"):
            more = {"stored_left": True} if name == "vm" else {}
            await _send(scene, site, runs, check=checks[name], **(said | more))
    await _pass_time(scene, 100)

    assert _told(wire) == ([] if over else ["switch down"])


async def test_a_parent_read_half_way_through_a_backlog(
    db: AsyncSession, wire: Wire
) -> None:
    """The site's switch failed for a while in the cut, and half of the backlog that
    says so is in. The central agent finds the VM down: held back while the newest
    result of the switch is a failing one, and told once the rest says it is up."""
    scene, checks = await _site(db, {"link": 0, "switch": 1, "vm": 0})
    central, site = scene.agents
    await _send(scene, central, [(4, True)], check=checks["link"])
    await _send(scene, central, [(4, True)], check=checks["vm"])
    await _send(
        scene,
        site,
        [(4, True), (3, False)],
        check=checks["switch"],
        stored=True,
        stored_left=True,
    )
    await _send(scene, central, [(2, False)], check=checks["vm"])
    assert _told(wire) == []

    await _send(scene, site, [(2.5, True)], check=checks["switch"], stored=True)
    await _send(scene, site, [(1.5, True)], check=checks["switch"])
    await _send(scene, central, [(1, False)], check=checks["vm"])

    assert _told(wire) == ["vm down"]


async def test_a_parent_found_down_by_a_backlog_that_waits(
    db: AsyncSession, wire: Wire
) -> None:
    """The switch's own alert waits for the backlog to be whole; what depends on it
    does not wait to be held back."""
    scene, checks = await _site(db, {"link": 0, "switch": 1, "vm": 0})
    central, site = scene.agents
    await _send(scene, central, [(5, True)], check=checks["link"])
    await _send(scene, central, [(5, True)], check=checks["vm"])
    await _send(scene, site, [(1, False)], check=checks["switch"], stored_left=True)
    await _send(scene, central, [(0.5, False)], check=checks["vm"])
    assert _told(wire) == []

    await _send(
        scene, site, [(3, True), (2, False)], check=checks["switch"], stored=True
    )
    await _pass_time(scene, 100)
    assert _told(wire) == ["switch down"]
