"""A parent's returns are counted for each check above by itself, on each agent that runs
it, over the one run of failures there is, whatever is changed in the middle of it."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from alerts.test_a_held_outage_beside_the_other_rules import _measured
from alerts.test_parent_down_during_the_failures import (
    Played,
    Run,
    _played,
    family,
    send,
    told,
)
from alerts.test_silence_alerts import _agent, _alert, _check, _evaluate
from app.core.datetime_utils import utc_now
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from fixtures.alert_scene import FIRST, SECOND, Wire, open_wire, second_provider
from fixtures.factories import (
    make_alert_check_mapping,
    make_check,
    make_check_result,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
DOWN = ["child down"]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _flap(played: Played, minute: int, parent: str = "parent") -> list[str]:
    """What is told as `parent` is down while the child fails, and back half a minute
    later."""
    await played.run(parent, minute, False)
    said = await played.run("child", minute + 0.2, False)
    await played.run(parent, minute + 0.5, True)
    return said


async def test_checks_above_that_fail_in_turn_are_each_counted(
    db: AsyncSession, wire: Wire
) -> None:
    """Three of them, one down at a time: the first to have come back three times is the
    first that holds nothing."""
    played = await _played(db, wire)
    names, below = ["parent", "p1", "p2"], played.checks["parent"]
    for name in names[1:]:
        above = make_check(agent_id=below.agent_id, display_name=name)
        db.add(above)
        await db.flush()
        below.depends_on_check_id = above.id
        played.checks[name] = below = above
    await db.flush()
    said = [await _flap(played, n, names[n % 3]) for n in range(14)]
    assert [n for n, each in enumerate(said) if each == DOWN] == [9]


async def test_a_parent_two_agents_run_is_counted_on_each(
    db: AsyncSession, wire: Wire
) -> None:
    scene, checks = await family(db, "child", failures=1, agents=2, mode="replicate")
    parent, child = checks["parent"], checks["child"]
    start, said = utc_now() - timedelta(hours=1), []
    for n in range(9):
        who, at = scene.agents[n % 2], start + timedelta(minutes=n)
        await send(scene, who, [Run(parent, at, False)])
        before = len(wire.got)
        failed = Run(child, at + timedelta(seconds=12), False)
        await send(scene, scene.agents[-1], [failed])
        said += [n for each in told(wire)[before:] if each == "child down"]
        await send(scene, who, [Run(parent, at + timedelta(seconds=30), True)])
    assert said == [6]


async def test_a_parent_switched_off_and_on_again_holds_what_was_told(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire)
    parent_id = played.checks["parent"].id
    assert await _flap(played, 0) == []
    await played.run("parent", 1, False)
    assert await played.run("child", 1.2, False) == []
    await CheckCoreService.update_check(db, parent_id, CheckUpdate(enabled=False))
    assert await played.run("child", 2.2, False) == DOWN
    await CheckCoreService.update_check(db, parent_id, CheckUpdate(enabled=True))
    assert [await _flap(played, n) for n in range(3, 8)] == [[]] * 5
    assert await played.run("child", 9, True) == ["child up"]


async def test_another_parent_that_keeps_coming_back_is_counted_from_its_first(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire)
    child = played.checks["child"]
    other = make_check(agent_id=child.agent_id, display_name="other")
    db.add(other)
    await db.flush()
    played.checks["other"] = other
    assert [await _flap(played, n) for n in range(3)] == [[], [], []]
    await CheckCoreService.update_check(
        db, child.id, CheckUpdate(depends_on_check_id=other.id)
    )
    said = [await _flap(played, n, "other") for n in range(3, 8)]
    assert said == [[], [], [], DOWN, []]


async def test_reminders_go_on_under_a_parent_that_holds_no_longer(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire)
    played.checks["child"].resend_notification_after = 2
    played.scene.alert.max_resends = 5
    await db.flush()
    said = [len(await _flap(played, n)) for n in range(10)]
    assert said == [0, 0, 0, 1, 0, 1, 0, 1, 0, 1]
    assert await played.run("child", 11, True) == ["child up"]


async def test_slow_then_down_then_slow_is_one_breach(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire)
    alert = played.scene.alert
    alert.trigger_type = "threshold"
    alert.trigger_config = {"metric": "latency_ms", "operator": ">", "value": 100}
    await db.flush()
    said = []
    for n in range(8):
        await played.run("parent", n, False)
        if n % 2:
            said += await played.run("child", n + 0.2, False)
        else:
            said += await _measured(played, n + 0.2, latency=500.0)
        await played.run("parent", n + 0.5, True)
    said += await _measured(played, 9, latency=5.0)
    assert said == ["child down", "child up"]


async def test_a_silence_is_told_once_the_check_that_held_it_is_deleted(
    db: AsyncSession, wire: Wire
) -> None:
    now = utc_now()
    home = await _agent(db, last_seen=now)
    away = await _agent(db, last_seen=now - timedelta(minutes=10))
    link = await _check(db, home, last_result_ago=None, display_name="link")
    own = await _check(db, away, last_result_ago=None)
    away.depends_on_check_id = link.id
    await _alert(db, "agent_offline", [own], resend_interval_minutes=None)
    db.add_all(
        make_check_result(
            check_id=link.id,
            agent_id=home.id,
            timestamp=now - timedelta(minutes=n, seconds=5),
            success=False,
        )
        for n in range(11)
    )
    await db.flush()
    await _evaluate(db)
    assert wire.told() == []

    await CheckCoreService.delete_check(db, link.id)
    await db.flush()
    await db.refresh(away)
    for _ in range(2):
        await _evaluate(db)
        assert wire.told() == ["down"]
    away.last_seen = utc_now()
    await db.flush()
    await _evaluate(db)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("owed", ["added", "limited"])
async def test_a_provider_owed_its_first_notice_waits_for_the_parent_too(
    db: AsyncSession, wire: Wire, owed: str
) -> None:
    """One provider was told before the parent went down. The other, put on the alert
    since or with no room left then, is told as the parent is back, and the first
    nothing twice."""
    played = await _played(db, wire)
    scene, child = played.scene, played.checks["child"]
    child.resend_notification_after = 3
    if owed == "limited":
        second = await second_provider(scene)
        second.rate_limit_count, second.rate_limit_window_minutes = 1, 60
        await scene.db.flush()
        other = make_check(agent_id=child.agent_id, display_name="busy")
        db.add(other)
        await db.flush()
        db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=other.id))
        await db.flush()
        await send(scene, scene.agents[0], [Run(other, played.start, False)])
    await db.flush()
    before = len(wire.told(SECOND))
    assert "child down" in await played.run("child", 0.2, False)
    assert len(wire.told(SECOND)) == before
    if owed == "added":
        second = await second_provider(scene)
    else:
        second.rate_limit_count = None
        await db.flush()
    for minute in range(1, 5):
        await played.run("parent", minute, False)
        assert await played.run("child", minute + 0.2, False) == []
    await played.run("parent", 5, True)
    told_first = len(wire.told(FIRST))
    await played.run("child", 5.2, False)
    assert len(wire.told(SECOND)) == before + 1
    # Its reminder, due since the third failure, and no more.
    assert len(wire.told(FIRST)) == told_first + 1
    assert await played.run("child", 6.2, True) == ["child up", "child up"]
