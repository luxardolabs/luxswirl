"""Maintenance windows over a check that is switched off, changed or snoozed meanwhile: what
is owed when nothing says how it is as the window closes, and what an old result may not
tell."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.crud.maintenance_window_crud import MaintenanceHoldCRUD
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.heartbeat_model import Heartbeat
from app.schemas.alert_schema import AlertUpdate
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.heartbeats import (
    make_heartbeat,
    minute_pass,
    set_calls,
    stored_result,
    watch_all,
)
from fixtures.maintenance import close_window, holds, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SLOW = {
    "trigger_type": "threshold",
    "trigger_config": {"metric": "latency_ms", "operator": ">", "value": 100},
}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _run(
    scene: Scene, who: Agent, ago: float, ok: bool, latency: float = 5.0
) -> None:
    answer = await CheckResultCoreService.process_agent_report(
        scene.db,
        AgentReportRequest(
            agent_id=who.id,
            checks=[
                CheckResultCreate(
                    timestamp=utc_now() - timedelta(minutes=ago),
                    success=ok,
                    latency_ms=latency if ok else None,
                    error=None if ok else "timeout",
                    check_id=str(scene.check.id),
                    display_name=scene.check.display_name,
                    check_type="ping",
                    target="192.0.2.10",
                )
            ],
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == 1, answer
    await deliver_in(scene.db)


async def _edit(scene: Scene, ago: float) -> None:
    await CheckCoreService.update_check(
        scene.db,
        scene.check.id,
        CheckUpdate(target="192.0.2.20"),
        actor_is_admin=True,
    )
    await scene.db.execute(
        update(Check).values(updated_at=utc_now() - timedelta(minutes=ago))
    )
    scene.db.expire_all()
    for each in (scene.check, scene.alert, *scene.agents):
        await scene.db.refresh(each)


async def _snooze_over(db: AsyncSession) -> None:
    await db.execute(
        update(AlertCheckMapping).values(snoozed_until=utc_now() - timedelta(seconds=1))
    )
    db.expire_all()


@pytest.mark.parametrize("snoozed", ["never", "after the end", "before the end"])
async def test_snoozed_before_the_outage_ends_inside(
    db: AsyncSession, wire: Wire, snoozed: str
) -> None:
    """Told down; the operator snoozes it; it ends inside; the snooze outlasts the
    window. maintenance.md: the recovery is sent once the snooze ends."""
    scene = await make_scene(db)
    await _run(scene, scene.agents[0], 65, False)
    assert wire.told() == ["down"]
    window = await open_window(db, checks=[scene.check.id])
    if snoozed == "before the end":
        await AlertCoreService.snooze_alert_check(
            db, scene.alert.id, scene.check.id, 60
        )
    await _run(scene, scene.agents[0], 30, True)
    if snoozed == "after the end":
        await AlertCoreService.snooze_alert_check(
            db, scene.alert.id, scene.check.id, 60
        )
    await close_window(db, window)
    await release_in(db)
    if snoozed != "never":
        assert wire.told() == ["down"]
        await _snooze_over(db)
        await release_in(db)
        await _run(scene, scene.agents[0], 0, True)
    assert wire.told() == ["down", "up"]


OFF = ["left alone", "edited", "check off", "agent paused", "agent disabled"]


@pytest.mark.parametrize("how", OFF)
@pytest.mark.parametrize("windowed", [False, True])
async def test_a_new_outage_after_a_window_closed_with_nothing_to_judge(
    db: AsyncSession, wire: Wire, how: str, windowed: bool
) -> None:
    """Hourly check. Told down, over, then taken off (or edited) for the work, on again
    after it; its first run then fails: a new outage."""
    scene = await make_scene(db, interval_seconds=3600)
    agent, check_id = scene.agents[0], scene.check.id
    await _run(scene, scene.agents[0], 65, False)
    assert wire.told() == ["down"]
    window = await open_window(db, checks=[check_id]) if windowed else None
    await _run(scene, scene.agents[0], 30, True)
    if how == "edited":
        await CheckCoreService.update_check(
            db, check_id, CheckUpdate(description="new disk"), actor_is_admin=True
        )
        await db.execute(
            update(Check).values(updated_at=utc_now() - timedelta(minutes=10))
        )
    elif how == "check off":
        await CheckCoreService.bulk_set_enabled(
            db, [check_id], enabled=False, actor_is_admin=True
        )
    elif how == "agent paused":
        await AgentCoreService.pause_agent(db, agent.id)
    elif how == "agent disabled":
        await AgentCoreService.disable_agent(db, agent.id)
    db.expire_all()
    for each in (scene.check, scene.alert, agent):
        await db.refresh(each)
    if window is not None:
        await db.refresh(window)
        await close_window(db, window)
    await release_in(db, waited=6)
    # Nothing says how it is: nothing is sent, and what was held is still owed.
    if windowed:
        assert wire.told() == ["down", *(["up"] if how == "left alone" else [])]
    if how == "check off":
        await CheckCoreService.bulk_set_enabled(
            db, [check_id], enabled=True, actor_is_admin=True
        )
    elif how == "agent paused":
        await AgentCoreService.resume_agent(db, agent.id)
    elif how == "agent disabled":
        await AgentCoreService.enable_agent(db, agent.id)
    db.expire_all()
    for each in (scene.check, scene.alert, agent):
        await db.refresh(each)
    await _run(scene, scene.agents[0], 0, False)
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]
    assert await holds(db, still=True) == []


@pytest.mark.parametrize("windowed", [False, True])
async def test_a_heartbeat_switched_off_and_on_inside(
    db: AsyncSession, wire: Wire, windowed: bool
) -> None:
    """Failed inside, switched off for the work and on again: it is waited for a whole
    period from then, and its health is unknown. Nothing is down."""
    check_id, _ = await make_heartbeat(db, period_seconds=3600, grace_seconds=60)
    await watch_all(db)
    window = await open_window(db, checks=[check_id])
    await stored_result(db, check_id, timedelta(minutes=30), error="failed")
    await set_calls(db, check_id, due=timedelta(minutes=30), called=None)
    await deliver_in(db)
    assert await holds(db, still=True) == ["patch night"]
    for on in (False, True):
        await CheckCoreService.bulk_set_enabled(
            db, [check_id], enabled=on, actor_is_admin=True
        )
    beat = await db.get(Heartbeat, check_id, populate_existing=True)
    assert beat is not None and beat.last_success is None
    if windowed:
        await close_window(db, window)
        await release_in(db)
    await minute_pass(db)
    await deliver_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("change", [None, "off and on"])
@pytest.mark.parametrize("ends_down", [False, True])
async def test_an_alert_switched_under_a_snooze_with_a_hold(
    db: AsyncSession, wire: Wire, change: str | None, ends_down: bool
) -> None:
    scene = await make_scene(db)
    await _run(scene, scene.agents[0], 65, False)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, scene.agents[0], 30, True)
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 60)
    if change == "off and on":
        for on in (False, True):
            await AlertCoreService.update_alert(
                db, scene.alert.id, AlertUpdate(is_enabled=on)
            )
    await close_window(db, window)
    await release_in(db)
    if ends_down:
        await _run(scene, scene.agents[0], 0.5, False)
    await release_in(db)
    assert wire.told() == ["down"]
    await _snooze_over(db)
    await release_in(db)
    assert wire.told() == ["down", "up", *(["down"] if ends_down else [])]
    assert await holds(db, still=True) == []


@pytest.mark.parametrize("both_ran_since", [True, False])
async def test_a_siblings_stale_failure_after_an_edit(
    db: AsyncSession, wire: Wire, both_ran_since: bool
) -> None:
    """a: told down before, up inside, down again; the target is then corrected. b has
    run the check since and passes; a has not yet (hourly)."""
    scene = await make_scene(db, agents=2, mode="replicate", interval_seconds=3600)
    a, b = scene.agents
    await _run(scene, b, 66, True)
    await _run(scene, a, 65, False)
    assert wire.told() == ["down"]
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, a, 30, True)
    await _run(scene, a, 20, False)
    await _edit(scene, 10)
    await _run(scene, b, 5, True)
    if both_ran_since:
        await _run(scene, a, 4, True)
    await db.refresh(window)
    await close_window(db, window)
    await release_in(db)
    assert wire.told().count("down") == 1, wire.told()


@pytest.mark.parametrize("both_ran_since", [True, False])
async def test_a_siblings_stale_latency_after_an_edit(
    db: AsyncSession, wire: Wire, both_ran_since: bool
) -> None:
    """a was slow inside, before the target was changed; b has run it since."""
    scene = await make_scene(
        db, agents=2, mode="replicate", interval_seconds=3600, alert=SLOW
    )
    a, b = scene.agents
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, b, 31, True)
    await _run(scene, a, 30, True, 900.0)
    await _edit(scene, 10)
    await _run(scene, b, 5, True)
    if both_ran_since:
        await _run(scene, a, 4, True)
    await db.refresh(window)
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("snoozed", [False, True])
async def test_slow_told_then_snoozed_and_fast_again_inside(
    db: AsyncSession, wire: Wire, snoozed: bool
) -> None:
    """The snooze is over before the window is."""
    scene = await make_scene(db, alert=SLOW)
    a = scene.agents[0]
    await _run(scene, a, 65, True, 900.0)
    assert wire.told() == ["down"]
    window = await open_window(db, checks=[scene.check.id])
    if snoozed:
        await AlertCoreService.snooze_alert_check(
            db, scene.alert.id, scene.check.id, 15
        )
    await _run(scene, a, 30, True)
    if snoozed:
        await _snooze_over(db)
        for each in (scene.check, scene.alert, a, window):
            await db.refresh(each)
    await _run(scene, a, 5, True)
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("windowed", [False, True])
async def test_a_new_outage_found_by_the_agent_that_took_over(
    db: AsyncSession, wire: Wire, windowed: bool
) -> None:
    """Hourly. Told down before, up inside on its agent, which then goes down for the
    work; the other of the pool takes the check and finds it down after the window."""
    scene = await make_scene(db, agents=2, mode="distribute", interval_seconds=3600)
    owner, other = scene.owner_and_other()
    await scene.report(owner, utc_now() - timedelta(minutes=65), False)
    window = await open_window(db, checks=[scene.check.id]) if windowed else None
    await scene.report(owner, utc_now() - timedelta(minutes=30), True)
    owner.status = "offline"
    owner.last_seen = utc_now() - timedelta(minutes=20)
    other.last_seen = utc_now()
    await db.flush()
    if window is not None:
        await close_window(db, window)
    await release_in(db, heard=False, waited=6)
    owner.last_seen = utc_now() - timedelta(minutes=20)
    other.last_seen = utc_now()
    await db.flush()
    await scene.report(other, utc_now(), False)
    await release_in(db, heard=False)
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("fails", [False, True])
async def test_an_agent_that_has_not_run_a_changed_check_speaks_when_it_does(
    db: AsyncSession, wire: Wire, fails: bool
) -> None:
    """Judged at the window's end on its sibling alone; its own next word counts."""
    scene = await make_scene(db, agents=2, mode="replicate", interval_seconds=3600)
    a, b = scene.agents
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, b, 31, True)
    await _run(scene, a, 30, False)
    await _edit(scene, 10)
    await _run(scene, b, 5, True)
    await db.refresh(window)
    await close_window(db, window)
    await release_in(db)
    # Its sibling runs it again, before it has.
    await _run(scene, b, 0.5, True)
    await release_in(db)
    assert wire.told() == []
    await _run(scene, a, 0.2, not fails)
    await release_in(db)
    assert wire.told() == (["down"] if fails else [])
    assert await holds(db, still=True) == []


@pytest.mark.parametrize("sibling_fails", [False, True])
async def test_a_changed_checks_outage_is_told_though_one_agent_has_not_run_it(
    db: AsyncSession, wire: Wire, sibling_fails: bool
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate", interval_seconds=3600)
    a, b = scene.agents
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, a, 30, False)
    await _edit(scene, 10)
    await _run(scene, b, 5, not sibling_fails)
    await db.refresh(window)
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == (["down"] if sibling_fails else [])


async def test_a_check_left_off_is_not_shown_as_held_for_ever(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, scene.agents[0], 30, False)
    await CheckCoreService.bulk_set_enabled(
        db, [scene.check.id], enabled=False, actor_is_admin=True
    )
    await db.refresh(window)
    await close_window(db, window)
    await release_in(db, waited=6)
    assert wire.told() == []
    assert await holds(db, still=True) == ["patch night"]
    # The worker does not go back to it meanwhile.
    assert await AlertDecisionCoreService.checks_released(db) == []
    now = utc_now()
    assert await MaintenanceHoldCoreService.held_since(db, now) == []
    (held,) = await MaintenanceHoldCoreService.held_since(db, now - timedelta(hours=1))
    assert held.hold.ended_at is not None
    assert await MaintenanceHoldCRUD.delete_released_before(db, now) == 1


@pytest.mark.parametrize("seed", range(40))
async def test_random_runs_with_changes_and_snoozes(
    db: AsyncSession, wire: Wire, seed: int
) -> None:
    """One agent; inside the window the check is edited, switched off and on, its agent
    paused and resumed, its alert snoozed, at random. After it, exactly what an operator
    is owed is told: the end of an outage told before, and one that goes on."""
    rnd = random.Random(seed)
    scene = await make_scene(db, interval_seconds=3600)
    agent, check_id = scene.agents[0], scene.check.id
    said: list[str] = []
    seen: list[bool] = []

    async def run(ago: float) -> None:
        ok = rnd.random() < 0.5
        seen.append(ok)
        said.append(f"{'up' if ok else 'down'}@{ago}")
        await _run(scene, agent, ago, ok)

    async def fresh() -> None:
        db.expire_all()
        for each in (scene.check, scene.alert, scene.provider, agent, window):
            await db.refresh(each)

    async def switch(what: str, *, on: bool) -> None:
        said.append(f"{what} {'on' if on else 'off'}")
        if what == "check":
            await CheckCoreService.bulk_set_enabled(
                db, [check_id], enabled=on, actor_is_admin=True
            )
        elif on:
            await AgentCoreService.resume_agent(db, agent.id)
        else:
            await AgentCoreService.pause_agent(db, agent.id)

    await run(65)
    before = [] if seen[0] else ["down"]
    assert wire.told() == before
    window = await open_window(db, checks=[check_id])
    off: str | None = None
    for ago in (50, 40, 30, 20, 10):
        if rnd.random() < 0.7:
            await run(ago)
        step = rnd.choice(["edit", "snooze", "check", "agent", "nothing", "nothing"])
        if step == "edit":
            said.append("edit")
            await _edit(scene, ago - 1)
        elif step == "snooze":
            said.append("snooze")
            await AlertCoreService.snooze_alert_check(db, scene.alert.id, check_id, 60)
        elif step != "nothing":
            await switch(step, on=False)
            if ago == 10 and rnd.random() < 0.7:
                off = step
            else:
                await switch(step, on=True)
            # As if it had been done then.
            await db.execute(
                update(Check).values(updated_at=utc_now() - timedelta(minutes=ago - 1))
            )
        await fresh()
    await close_window(db, window)
    await release_in(db, waited=6)
    if off is not None:
        await switch(off, on=True)
        await fresh()
    await _snooze_over(db)
    await fresh()
    await release_in(db)
    await run(0)
    await release_in(db)
    inside, now_up = seen[1:-1], seen[-1]
    ended = bool(before) and (any(inside) or now_up)
    goes_on = not now_up and (ended or not before)
    possible = [["up"] * ended + ["down"] * goes_on]
    if now_up and inside and not inside[-1] and (any(inside) or not before):
        # Told as going on at the window's end, when its last result inside still spoke.
        possible.append(["up"] * bool(before) + ["down", "up"])
    assert wire.told()[len(before) :] in possible, (said, wire.told(), possible)
    assert await holds(db, still=True) == []
