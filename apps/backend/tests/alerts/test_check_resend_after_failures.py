"""A check's own "Resend Notification After": an outage is told again each time the
check has failed that many times in a row since it was last told of, beside the alert's
resend interval and within its max resends, a snooze, a maintenance window and the
provider's rate limit."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from alerts.test_backlog_beside_the_other_rules import _pass_time, _send
from app.core.datetime_utils import utc_now
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.enum_model import NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
from app.services.core.alert_core_service import AlertCoreService
from fixtures.alert_scene import (
    FIRST,
    SECOND,
    Scene,
    Wire,
    make_scene,
    open_wire,
    second_provider,
)
from fixtures.factories import make_check
from fixtures.heartbeats import (
    HOUR,
    make_heartbeat,
    minute_pass,
    set_calls,
    watch_all,
)
from fixtures.maintenance import close_window, look_in, open_window, release_in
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


async def test_one_reminder_waits_for_a_provider_that_is_down(
    db: AsyncSession, wire: Wire
) -> None:
    """Somebody was told, then the provider is out for ten failures: at its return it
    is sent one, and the next after as many failures from then."""
    scene = await make_scene(db, resend_notification_after=2)
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(FIRST)
    await scene.fail(start, 1, 10)
    assert await _counts(db) == [0, 1]
    wire.dead.clear()
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.status == NotificationStatus.RETRYING)
        .values(
            sent_at=NotificationLog.sent_at - timedelta(minutes=20),
            next_attempt_at=start,
        )
    )
    await deliver_in(db, now=start + timedelta(minutes=10, seconds=30))
    assert wire.told() == ["down"] * 2
    await scene.fail(start, 11, 11)
    assert wire.told() == ["down"] * 2
    await scene.fail(start, 12, 14)
    assert wire.told() == ["down"] * 4


async def test_so_does_one_of_the_alerts_own_interval(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": 5})
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(FIRST)
    for n in range(1, 6):
        await scene.age_log(6)
        await scene.fail(start, n, n)
    assert await _counts(db) == [0, 1]
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == ["down"] * 2
    await scene.age_log(16)
    await scene.fail(start, 6, 6)
    assert wire.told() == ["down"] * 3


async def test_a_provider_that_is_down_holds_up_no_other(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=2)
    await second_provider(scene)
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(FIRST)
    await scene.fail(start, 1, 6)
    assert wire.told(SECOND) == ["down"] * 4
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told(FIRST) == ["down"] * 2


async def test_a_reminder_that_failed_for_good_is_followed_by_another(
    db: AsyncSession, wire: Wire
) -> None:
    """Not at once: a provider that refuses is tried a few times an hour."""
    scene = await make_scene(db, resend_notification_after=1)
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(FIRST)
    await scene.fail(start, 1, 1)
    # Its last attempt, the fifth, is four hours from now.
    for hours in range(1, 6):
        await deliver_in(db, now=utc_now() + timedelta(hours=hours))
    wire.dead.clear()
    await scene.fail(start, 2, 4)
    assert wire.told() == ["down"]
    await scene.age_log(5 * 60 + 1)
    await scene.fail(start, 5, 5)
    assert wire.told() == ["down"] * 2


async def test_one_that_reached_some_of_its_recipients_puts_off_no_reminder(
    db: AsyncSession, wire: Wire
) -> None:
    """A mail server that refuses one address of three ends the delivery as failed."""
    scene = await make_scene(db, resend_notification_after=2)
    start = _start()
    await scene.fail(start, 0, 0)
    await db.execute(
        update(NotificationLog).values(status=NotificationStatus.FAILED, reached=True)
    )
    await scene.fail(start, 1, 2)
    assert wire.told() == ["down"] * 2


async def test_what_a_rate_limit_leaves_no_room_for_uses_up_no_resend(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert={"max_resends": 3}, resend_notification_after=1)
    scene.provider.rate_limit_count = 2
    scene.provider.rate_limit_window_minutes = 60
    start = _start()
    await scene.fail(start, 0, 8)
    assert wire.told() == ["down"] * 2
    await scene.age_log(61)
    await scene.fail(start, 9, 12)
    assert wire.told() == ["down"] * 4
    await scene.age_log(61)
    await scene.fail(start, 13, 14)
    assert await _counts(db) == [0, 1, 2, 3]


async def test_a_reminder_a_window_puts_off_holds_up_no_other_agents(
    db: AsyncSession, wire: Wire
) -> None:
    """Of a replicate check, one agent goes into maintenance with its reminder still to
    be delivered; the other's failures are told."""
    scene = await make_scene(
        db, agents=2, mode="replicate", resend_notification_after=2
    )
    covered, other = scene.agents
    ago = [utc_now() - timedelta(minutes=20 - n) for n in range(20)]
    await scene.report(covered, ago[0], False)
    wire.dead.add(FIRST)
    await scene.report(covered, ago[1], False)
    await scene.report(covered, ago[2], False)
    assert await _counts(db) == [0, 1]
    wire.dead.clear()
    window = await open_window(db, agents=[covered.id], since=10)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == ["down"]
    for n in (12, 13, 14, 15):
        await scene.report(other, ago[n], False)
    told = len(wire.told())
    assert 2 <= told <= 3
    await close_window(db, window)
    await look_in(db)
    assert len(wire.told()) - told <= 1


@pytest.mark.parametrize("order", ["live-first", "stored-first"])
async def test_what_a_cut_off_agent_kept_is_one_reminder(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    """Told down, then cut off for forty failures: at its return the outage that went
    on is told again once."""
    scene = await make_scene(db, resend_notification_after=3)
    agent = scene.agents[0]
    await _send(scene, agent, [(61, False)])
    kept: list[tuple[float, bool]] = [(float(n), False) for n in range(60, 19, -1)]
    if order == "live-first":
        await _send(scene, agent, [(5, False)], stored_left=True)
        await _send(scene, agent, kept, stored=True)
    else:
        await _send(scene, agent, kept, stored=True)
        await _send(scene, agent, [(5, False)])
    await _pass_time(scene, 100)
    assert wire.told() == ["down"] * 2


@pytest.mark.parametrize("ahead", [-4, 4])
async def test_two_agents_whose_clocks_differ_are_one_outage(
    db: AsyncSession, wire: Wire, ahead: int
) -> None:
    """Eighteen failures of each, told again every sixth: three times, or once more or
    less for the minutes between the two clocks."""
    scene = await make_scene(
        db, agents=2, mode="replicate", resend_notification_after=6
    )
    start = utc_now() - timedelta(minutes=30)
    one, other = scene.agents
    for n in range(19):
        at = start + timedelta(minutes=n)
        await scene.report(one, at, False)
        await scene.report(other, at + timedelta(minutes=ahead, seconds=20), False)
    assert 3 <= len(wire.told()) <= 5


async def test_a_parents_mute_holds_it(db: AsyncSession, wire: Wire) -> None:
    scene = await make_scene(db, resend_notification_after=2)
    parent = make_check(agent_id=scene.agents[0].id)
    db.add(parent)
    await db.flush()
    scene.check.depends_on_check_id = parent.id
    await db.flush()
    start = utc_now() - timedelta(minutes=20)
    await scene.report(scene.agents[0], start, True, check=parent)
    await scene.fail(start, 0, 0)
    assert wire.told() == ["down"]
    for n in range(1, 10):
        at = start + timedelta(minutes=n)
        await scene.report(scene.agents[0], at, False, check=parent)
        await scene.report(scene.agents[0], at + timedelta(seconds=5), False)
    assert wire.told() == ["down"]
    at = start + timedelta(minutes=10)
    await scene.report(scene.agents[0], at, True, check=parent)
    await scene.fail(start, 11, 11)
    assert wire.told() == ["down"] * 2


async def test_a_backlog_decided_at_once_is_one_notice(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=2)
    start = utc_now() - timedelta(minutes=9)
    for n in range(8):
        await scene.store(scene.agents[0], start + timedelta(minutes=n), False)
    await deliver_in(db)
    assert wire.told() == ["down"]
    await scene.fail(start, 8, 8)
    assert wire.told() == ["down"] * 2


async def test_switched_on_again_is_one_notice_then_counts(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, resend_notification_after=3)
    start = utc_now() - timedelta(minutes=20)
    await scene.fail(start, 0, 2)
    await AlertCoreService.update_alert(
        db, scene.alert.id, AlertUpdate(is_enabled=False)
    )
    await scene.fail(start, 3, 6)
    await AlertCoreService.update_alert(
        db, scene.alert.id, AlertUpdate(is_enabled=True)
    )
    await scene.fail(start, 7, 9)
    assert wire.told() == ["down"] * 2
    await scene.fail(start, 10, 10)
    assert wire.told() == ["down"] * 3
