"""A check's own "Resend Notification After": an outage is told again each time the
check has failed that many times in a row since it was last told of, beside the alert's
resend interval and within its max resends, a snooze, a maintenance window and the
provider's rate limit."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.notification_log_model import NotificationLog
from app.services.core.alert_core_service import AlertCoreService
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.heartbeats import (
    HOUR,
    make_heartbeat,
    minute_pass,
    set_calls,
    watch_all,
)
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _start() -> datetime:
    return utc_now() - timedelta(minutes=20)


async def _counts(db: AsyncSession) -> list[int | None]:
    return list(
        await db.scalars(
            select(NotificationLog.resend_count).order_by(NotificationLog.decision_seq)
        )
    )


@pytest.mark.parametrize("trigger", ["status_change", "repeated_failure"])
async def test_an_outage_is_told_again_after_that_many_failures(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await make_scene(
        db, alert={"trigger_type": trigger}, resend_notification_after=3
    )
    await scene.fail(_start(), 0, 2)
    assert wire.told() == ["down"]
    await scene.fail(_start(), 3, 7)
    assert wire.told() == ["down"] * 3
    assert await _counts(db) == [0, 1, 2]


async def test_a_blank_value_changes_nothing(db: AsyncSession, wire: Wire) -> None:
    scene = await make_scene(db)
    await scene.fail(_start(), 0, 8)
    assert wire.told() == ["down"]


async def test_no_more_than_the_alerts_max_resends(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert={"max_resends": 2}, resend_notification_after=1)
    await scene.fail(_start(), 0, 8)
    assert wire.told() == ["down"] * 3


async def test_the_count_starts_again_with_the_next_outage(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=3)
    start = _start()
    await scene.fail(start, 0, 2)
    await scene.report(scene.agents[0], start + timedelta(minutes=3), True)
    await scene.fail(start, 4, 6)
    assert wire.told() == ["down", "up", "down"]
    await scene.fail(start, 7, 7)
    assert wire.told() == ["down", "up", "down", "down"]


async def test_the_interval_and_the_count_each_start_again_with_a_resend(
    db: AsyncSession, wire: Wire
) -> None:
    """Whichever is due first resends."""
    scene = await make_scene(
        db, alert={"resend_interval_minutes": 30}, resend_notification_after=3
    )
    start = _start()
    await scene.fail(start, 0, 1)
    assert wire.told() == ["down"]
    await scene.age_log(31)
    await scene.fail(start, 2, 2)
    assert wire.told() == ["down"] * 2
    await scene.fail(start, 3, 4)
    assert wire.told() == ["down"] * 2
    await scene.fail(start, 5, 5)
    assert wire.told() == ["down"] * 3


async def test_a_snooze_holds_it_and_one_is_told_after(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=2)
    start = _start()
    await scene.fail(start, 0, 0)
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 60)
    await scene.fail(start, 1, 6)
    assert wire.told() == ["down"]
    await db.execute(
        update(AlertCheckMapping).values(snoozed_until=utc_now() - timedelta(seconds=1))
    )
    await scene.fail(start, 7, 8)
    assert wire.told() == ["down"] * 2


async def test_a_maintenance_window_holds_it_and_one_is_told_after(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=2)
    await scene.report(scene.agents[0], utc_now() - timedelta(minutes=65), False)
    window = await open_window(db, checks=[scene.check.id])
    for ago in (30, 25, 20, 15):
        await scene.report(scene.agents[0], utc_now() - timedelta(minutes=ago), False)
    assert wire.told() == ["down"]
    await close_window(db, window)
    await scene.report(scene.agents[0], utc_now(), False)
    await release_in(db)
    assert wire.told() == ["down"] * 2


async def test_the_providers_rate_limit_still_holds(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=1)
    scene.provider.rate_limit_count = 2
    scene.provider.rate_limit_window_minutes = 60
    await scene.fail(_start(), 0, 6)
    assert wire.told() == ["down"] * 2


async def test_an_outage_nobody_was_told_of_has_no_reminders(
    db: AsyncSession, wire: Wire
) -> None:
    """Its first notification is tried again by the delivery's own rules: a reminder at
    each failure would pile up at a provider that is down."""
    scene = await make_scene(db, resend_notification_after=1)
    wire.dead.add(FIRST)
    await scene.fail(_start(), 0, 6)
    assert await _counts(db) == [0]
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == ["down"]


@pytest.mark.parametrize(
    ("sibling_ok", "told"),
    [(True, [1, 1, 1, 2, 2, 2]), (False, [1, 1, 2, 2, 2, 3])],
)
async def test_each_agent_of_a_replicate_check_counts_its_own_failures(
    db: AsyncSession, wire: Wire, sibling_ok: bool, told: list[int]
) -> None:
    """Two agents that fail together are one outage, told again once one of them has
    failed that often, never at their failures added up; and a pass of the other
    neither counts nor starts the count again."""
    scene = await make_scene(
        db, agents=2, mode="replicate", resend_notification_after=3
    )
    start = _start()
    after: list[int] = []
    for n in range(len(told)):
        at = start + timedelta(minutes=n)
        await scene.report(scene.agents[0], at, False)
        await scene.report(scene.agents[1], at + timedelta(seconds=30), sibling_ok)
        after.append(len(wire.told("example.test")))
    assert after == told


async def test_failures_from_before_it_was_told_do_not_count(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(
        db,
        alert={"trigger_config": {"on_status": ["error"], "consecutive_failures": 4}},
        resend_notification_after=3,
    )
    await scene.fail(_start(), 0, 5)
    assert wire.told() == ["down"]
    await scene.fail(_start(), 6, 6)
    assert wire.told() == ["down"] * 2


async def test_a_heartbeat_counts_its_missed_calls_not_the_minutes_since(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    check_id, _ = await make_heartbeat(db, period_seconds=HOUR)
    # No form or API gives a heartbeat the setting.
    await db.execute(
        update(Check).where(Check.id == check_id).values(resend_notification_after=1)
    )
    await set_calls(db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=3))
    start = utc_now()
    assert await minute_pass(db, start) == [check_id]
    for minute in (1, 2, 3):
        assert await minute_pass(db, start + timedelta(minutes=minute)) == []
    await deliver_in(db)
    assert wire.told() == ["down"]
    assert await minute_pass(db, start + timedelta(minutes=61)) == [check_id]
    await deliver_in(db)
    assert wire.told() == ["down"] * 2


async def test_a_latency_alert_is_not_told_again_by_it(
    db: AsyncSession, wire: Wire
) -> None:
    """It counts failures, and a slow run is none."""
    config: dict[str, Any] = {"metric": "latency_ms", "operator": ">", "value": 1}
    scene: Scene = await make_scene(
        db,
        alert={"trigger_type": "threshold", "trigger_config": config},
        resend_notification_after=1,
    )
    for n in range(4):
        await scene.report(scene.agents[0], _start() + timedelta(minutes=n), True)
    assert wire.told() == ["down"]
