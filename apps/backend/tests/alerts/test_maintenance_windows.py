"""A maintenance window holds the notifications of what it covers, and tells after it
what still goes on: an outage inside it never, one going on at its end once, the end of
one told before it once it is over. Results are stored as ever."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_result_model import CheckResult
from app.models.maintenance_window_model import MaintenanceWindow
from app.models.notification_log_model import NotificationLog
from fixtures.alert_scene import (
    FIRST,
    SECOND,
    Scene,
    Wire,
    make_scene,
    open_wire,
    second_provider,
)
from fixtures.factories import make_agent, make_alert_check_mapping, make_check
from fixtures.maintenance import close_window, holds, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MODES = ["manual", "distribute", "replicate"]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _runs(scene: Scene, *runs: tuple[float, bool], who: Agent | None = None) -> None:
    """Each result (how many minutes ago, whether it passed), reported and delivered."""
    now = utc_now()
    for ago, ok in runs:
        await scene.report(
            who or scene.agents[0], now - timedelta(minutes=ago), ok
        )


async def _rows(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(NotificationLog)) or 0


async def _covering(scene: Scene, by: str, **over: Any) -> MaintenanceWindow:
    """A window open now that covers the scene's check `by` one of its ways."""
    named: dict[str, Any] = {}
    if by == "check":
        named["checks"] = [scene.check.id]
    elif by == "agent":
        named["agents"] = [agent.id for agent in scene.agents]
    elif by == "check tag":
        scene.check.tags = ["web", "patch"]
        named["tags"] = ["patch", "other"]
    else:
        for agent in scene.agents:
            agent.tags = ["rack-1"]
        named["tags"] = ["rack-1"]
    await scene.db.flush()
    return await open_window(scene.db, **named, **over)


@pytest.mark.parametrize("by", ["check", "agent", "check tag", "agent tag"])
@pytest.mark.parametrize("mode", MODES)
async def test_an_outage_inside_is_never_told(
    db: AsyncSession, wire: Wire, mode: str, by: str
) -> None:
    scene = await make_scene(db, mode=mode)
    window = await _covering(scene, by)
    await _runs(scene, (30, False), (29, False), (28, True))
    assert await _rows(db) == 0
    assert await holds(db) == ["patch night"]
    assert await holds(db, still=True) == []

    await close_window(db, window)
    await release_in(db)
    await _runs(scene, (0, True))
    assert wire.told() == []
    stored = select(func.count()).select_from(CheckResult)
    assert await db.scalar(stored) == 4

    await _runs(scene, (-0.1, False))
    assert wire.told() == ["down"]


@pytest.mark.parametrize("mode", MODES)
async def test_an_outage_going_on_at_the_end_is_told_once(
    db: AsyncSession, wire: Wire, mode: str
) -> None:
    """Without waiting for the check's next result, which may be hours away."""
    scene = await make_scene(db, mode=mode)
    window = await _covering(scene, "check")
    await _runs(scene, (30, False), (20, False))
    assert await release_in(db) == 0
    assert wire.told() == []

    await close_window(db, window)
    assert await release_in(db) == 1
    assert wire.told() == ["down"]
    assert await release_in(db) == 0
    await _runs(scene, (0, False))
    assert wire.told() == ["down"]
    await _runs(scene, (-0.1, True))
    assert wire.told() == ["down", "up"]


async def test_the_results_measured_at_the_end_are_waited_for(
    db: AsyncSession, wire: Wire
) -> None:
    """The last ones are still on their way when it closes: the check may be up."""
    scene = await make_scene(db)
    window = await _covering(scene, "check")
    await _runs(scene, (5, False))
    await close_window(db, window, ago=0.1)
    assert await release_in(db) == 0
    assert wire.told() == []
    # Measured before the end, decided after it.
    await _runs(scene, (0.4, False), (0.2, True))
    assert wire.told() == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("next_result", [True, None])
async def test_the_end_of_an_outage_told_before_it_is_told_after(
    db: AsyncSession, wire: Wire, mode: str, next_result: bool | None
) -> None:
    scene = await make_scene(db, mode=mode)
    await _runs(scene, (90, False))
    assert wire.told() == ["down"]
    window = await _covering(scene, "check")
    await _runs(scene, (30, True), (29, True))
    assert wire.told() == ["down"]
    assert await holds(db, still=True) == ["patch night"]

    await close_window(db, window)
    if next_result is not None:
        await _runs(scene, (0, next_result))
        assert wire.told() == ["down", "up"]
    await release_in(db)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("next_result", [False, None])
async def test_one_told_before_ended_inside_and_another_goes_on(
    db: AsyncSession, wire: Wire, mode: str, next_result: bool | None
) -> None:
    """The first gets its end, and the one going on is told as a new one."""
    scene = await make_scene(db, mode=mode)
    await _runs(scene, (90, False))
    window = await _covering(scene, "check")
    await _runs(scene, (30, True), (20, False))
    await close_window(db, window)
    if next_result is not None:
        await _runs(scene, (0, next_result))
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]
    await _runs(scene, (-0.1, True))
    assert wire.told() == ["down", "up", "down", "up"]


async def test_one_told_before_that_goes_on_throughout_is_not_told_again(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await _runs(scene, (90, False))
    window = await _covering(scene, "check")
    await _runs(scene, (30, False))
    await close_window(db, window)
    await release_in(db)
    await _runs(scene, (0, False))
    assert wire.told() == ["down"]


async def test_reminders_stop_inside_and_go_on_after(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": 5})
    await _runs(scene, (90, False))
    window = await _covering(scene, "check")
    await scene.age_log(10)
    await _runs(scene, (30, False))
    assert wire.told() == ["down"]
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down", "down"]


async def test_an_alert_with_no_recoveries_tells_the_outage_after_it(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert={"notify_on_recovery": False})
    await _runs(scene, (90, False))
    window = await _covering(scene, "check")
    await _runs(scene, (30, True), (20, False))
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down", "down"]


# ── A notification decided before the window ─────────────────────────────────


@pytest.mark.parametrize("ends", [True, False])
async def test_a_notice_not_yet_delivered_is_held(
    db: AsyncSession, wire: Wire, ends: bool
) -> None:
    scene = await make_scene(db)
    await scene.store(scene.agents[0], utc_now() - timedelta(minutes=70), False)
    wire.dead.add(FIRST)
    await deliver_in(db)
    window = await _covering(scene, "check")
    wire.dead.clear()
    tries = wire.tries
    await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    assert wire.tries == tries
    row = await db.scalar(select(NotificationLog))
    assert row is not None
    assert row.error_message == "maintenance: patch night"

    await _runs(scene, (30, ends))
    await close_window(db, window)
    # Its check is judged first: whether it is over is known then.
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == []
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=20))
    assert wire.told() == ([] if ends else ["down"])
    await _runs(scene, (0, True))
    assert wire.told() == ([] if ends else ["down", "up"])


async def test_a_recovery_not_yet_delivered_is_told_after(
    db: AsyncSession, wire: Wire
) -> None:
    """A snooze would suppress it, and nobody would hear that the outage ended."""
    scene = await make_scene(db)
    await _runs(scene, (90, False))
    wire.dead.add(FIRST)
    await _runs(scene, (80, True))
    window = await _covering(scene, "check")
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    assert wire.told() == ["down"]
    await close_window(db, window)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=20))
    assert wire.told() == ["down", "up"]


async def test_a_second_provider_is_told_after_what_goes_on(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await second_provider(scene)
    wire.dead.add(SECOND)
    await _runs(scene, (90, False))
    assert wire.told(FIRST) == ["down"]
    window = await _covering(scene, "check")
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    assert wire.told(SECOND) == []
    await close_window(db, window)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=20))
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], ["down"])


# ── Windows that change ──────────────────────────────────────────────────────


@pytest.mark.parametrize("change", ["deleted", "ended", "uncovers", "moved"])
async def test_a_window_changed_while_open(
    db: AsyncSession, wire: Wire, change: str
) -> None:
    scene = await make_scene(db)
    window = await _covering(scene, "check tag")
    await _runs(scene, (30, False))
    if change == "deleted":
        await db.delete(window)
    elif change == "ended":
        window.ends_at = utc_now() - timedelta(minutes=1)
    elif change == "uncovers":
        window.tags = ["other"]
    else:
        window.starts_at = utc_now() + timedelta(minutes=30)
    await db.flush()
    await release_in(db)
    assert wire.told() == ["down"]


async def test_windows_that_overlap_hold_until_the_last_closes(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    first = await open_window(db, checks=[scene.check.id], left=10, name="first")
    second = await open_window(db, checks=[scene.check.id], left=90, name="second")
    await _runs(scene, (30, False))
    assert await holds(db) == ["second"]
    await close_window(db, first)
    await release_in(db)
    assert wire.told() == []
    await close_window(db, second)
    await release_in(db)
    assert wire.told() == ["down"]


# ── Chains ───────────────────────────────────────────────────────────────────


async def _child(scene: Scene) -> tuple[Agent, Any]:
    """A check on an agent of its own that depends on the scene's, on the same alert."""
    agent = make_agent()
    scene.db.add(agent)
    await scene.db.flush()
    child = make_check(agent_id=agent.id, depends_on_check_id=scene.check.id)
    scene.db.add(child)
    await scene.db.flush()
    scene.db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=child.id))
    await scene.db.flush()
    return agent, child


@pytest.mark.parametrize("below", [True, False])
async def test_what_depends_on_a_covered_check(
    db: AsyncSession, wire: Wire, below: bool
) -> None:
    """The parent is up, so it mutes nobody: only the window can hold the child."""
    scene = await make_scene(db)
    agent, child = await _child(scene)
    await _covering(scene, "check", include_dependents=below)
    now = utc_now()
    await scene.report(scene.agents[0], now, True)
    await scene.report(agent, now, False, check=child)
    assert wire.told() == ([] if below else ["down"])


async def test_a_parent_outside_the_window_is_told_and_its_child_is_not(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    agent, child = await _child(scene)
    await open_window(db, checks=[child.id])
    now = utc_now()
    await scene.report(scene.agents[0], now, False)
    await scene.report(agent, now, False, check=child)
    assert [context.check_name for _, context in wire.got] == [
        scene.check.display_name
    ]


async def test_a_parent_in_the_window_still_mutes_its_child(
    db: AsyncSession, wire: Wire
) -> None:
    """The child outlives the parent's outage, so it is told: nothing covers it."""
    scene = await make_scene(db)
    agent, child = await _child(scene)
    await open_window(db, checks=[scene.check.id])
    now = utc_now()
    await scene.report(scene.agents[0], now - timedelta(minutes=2), False)
    await scene.report(agent, now - timedelta(minutes=2), False, check=child)
    assert wire.told() == []
    await scene.report(scene.agents[0], now - timedelta(minutes=1), True)
    await scene.report(agent, now, False, check=child)
    assert [context.check_name for _, context in wire.got] == [child.display_name]


# ── A replicate check of which one agent is covered ──────────────────────────


async def test_the_covered_agents_failures_are_held_and_its_siblings_are_told(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    covered, other = scene.agents
    window = await open_window(db, agents=[covered.id])
    await _runs(scene, (30, True), who=other)
    await _runs(scene, (29, False), who=covered)
    await _runs(scene, (28, True), who=other)
    assert wire.told() == []
    await _runs(scene, (27, False), who=other)
    assert wire.told() == ["down"]

    # Up everywhere but where the window covers: the end is owed, not told yet.
    await _runs(scene, (26, True), who=other)
    assert wire.told() == ["down"]
    await _runs(scene, (25, True), who=covered)
    await _runs(scene, (24, True), who=other)
    assert wire.told() == ["down", "up"]

    await _runs(scene, (20, False), who=covered)
    await _runs(scene, (19, True), who=other)
    assert wire.told() == ["down", "up"]
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]


async def test_the_end_a_covered_agent_keeps_back_is_told_after(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    covered, other = scene.agents
    window = await open_window(db, agents=[covered.id])
    await _runs(scene, (30, False), who=covered)
    await _runs(scene, (29, False), who=other)
    await _runs(scene, (28, True), who=other)
    await _runs(scene, (27, True), who=covered)
    assert wire.told() == ["down"]
    assert await holds(db, still=True)
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down", "up"]


async def test_a_distributed_check_speaks_from_an_agent_not_covered(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="distribute")
    owner, other = scene.owner_and_other()
    await open_window(db, agents=[owner.id])
    await _runs(scene, (5, False), who=owner)
    assert wire.told() == []
    owner.status = "offline"
    await db.flush()
    # The covered agent's last batch says nothing after the move, either.
    await _runs(scene, (4, False), who=owner)
    assert wire.told() == []
    await _runs(scene, (3, False), who=other)
    assert wire.told() == ["down"]
