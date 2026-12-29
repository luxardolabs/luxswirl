"""An outage that reached nobody (its provider disabled, its pair snoozed, its
delivery failed for good or dropped by a rate limit) is told once it can be,
while it goes on; one that ended untold is never told of, its end included. One
that somebody received, or may have, though its delivery failed, was told."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.notification_log_model import NotificationLog
from app.schemas.notification_provider_schema import NotificationProviderUpdate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import (
    FIRST,
    SECOND,
    Scene,
    Wire,
    make_scene,
    open_wire,
    second_provider,
)
from fixtures.factories import make_alert_check_mapping, make_check
from fixtures.mail import MailServer, listening
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _enable(scene: Scene, on: bool) -> None:
    await NotificationCoreService.update_provider(
        scene.db, scene.provider.id, NotificationProviderUpdate(is_enabled=on)
    )


async def _exhaust(scene: Scene) -> None:
    """The rest of a failed delivery's attempts, at their due times."""
    for late in (1, 4, 15, 46):
        await deliver_in(scene.db, now=utc_now() + timedelta(minutes=late))


async def _rows(scene: Scene) -> int:
    return (
        await scene.db.scalar(
            select(func.count())
            .select_from(NotificationLog)
            .where(NotificationLog.alert_id == scene.alert.id)
        )
    ) or 0


# --- the provider disabled ----------------------------------------------------


@pytest.mark.parametrize("off", [False, True], ids=["control", "disabled"])
async def test_an_outage_begun_with_its_provider_disabled_is_told_once_enabled(
    db: AsyncSession, wire: Wire, off: bool
) -> None:
    scene = await make_scene(db)
    start = utc_now() - timedelta(minutes=20)
    if off:
        await _enable(scene, False)
    await scene.fail(start, 0, 3)
    if off:
        # Nobody to tell: nothing more is queued while it stays disabled.
        assert await _rows(scene) == 1
        await _enable(scene, True)
    await scene.fail(start, 4, 7)
    await scene.report(scene.agents[0], start + timedelta(minutes=8), True)

    assert wire.told() == ["down", "up"]


async def test_an_outage_is_told_to_each_provider_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    second = await second_provider(scene, is_enabled=False)
    start = utc_now() - timedelta(minutes=20)
    await scene.fail(start, 0, 1)
    await NotificationCoreService.update_provider(
        db, second.id, NotificationProviderUpdate(is_enabled=True)
    )
    await scene.age_log(120)
    await scene.fail(start, 2, 4)

    assert wire.told(FIRST) == ["down"]
    assert wire.told(SECOND) == ["down"]


@pytest.mark.parametrize("enabled_after", [False, True])
async def test_an_outage_that_ended_untold_is_told_neither_start_nor_end(
    db: AsyncSession, wire: Wire, enabled_after: bool
) -> None:
    """The next outage is a new one."""
    scene = await make_scene(db)
    start = utc_now() - timedelta(minutes=20)
    await _enable(scene, False)
    await scene.fail(start, 0, 1)
    if not enabled_after:
        await _enable(scene, True)
    await scene.report(scene.agents[0], start + timedelta(minutes=2), True)
    if enabled_after:
        await _enable(scene, True)
    await scene.report(scene.agents[0], start + timedelta(minutes=3), True)
    assert wire.told() == []

    await scene.fail(start, 4, 5)
    assert wire.told() == ["down"]


# --- the pair snoozed between decision and delivery ---------------------------


@pytest.mark.parametrize("end", ["unsnoozed", "expired"])
@pytest.mark.parametrize("ended", [False, True], ids=["goes-on", "ended"])
async def test_an_outage_snoozed_before_its_delivery_is_told_after_the_snooze(
    db: AsyncSession, wire: Wire, end: str, ended: bool
) -> None:
    scene = await make_scene(db)
    (agent,) = scene.agents
    alert_id, check_id = scene.alert.id, scene.check.id
    start = utc_now() - timedelta(minutes=20)
    await scene.store(agent, start, False)
    await decide_in(db)
    await AlertCoreService.snooze_alert_check(db, alert_id, check_id)
    await scene.fail(start, 1, 2)
    assert wire.told() == []
    if ended:
        await scene.report(agent, start + timedelta(minutes=3), True)
    if end == "unsnoozed":
        await AlertCoreService.unsnooze_alert_check(db, alert_id, check_id)
    else:
        mapping = await AlertCRUD.get_check_mapping(db, alert_id, check_id)
        assert mapping is not None
        await db.refresh(mapping)
        mapping.snoozed_until = utc_now() - timedelta(minutes=1)
        await db.flush()
    if ended:
        await scene.report(agent, start + timedelta(minutes=4), True)
        assert wire.told() == []
        return
    await scene.fail(start, 4, 6)
    assert wire.told() == ["down"]


# --- the delivery failed for good, or dropped by the rate limit ---------------


@pytest.mark.parametrize("resend", [None, 30], ids=["no-resend", "resend"])
async def test_an_outage_whose_delivery_failed_is_told_late_once(
    db: AsyncSession, wire: Wire, resend: int | None
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": resend})
    start = utc_now() - timedelta(minutes=20)
    wire.dead.add(FIRST)
    await scene.fail(start, 0, 0)
    await _exhaust(scene)
    assert wire.tries == 5

    # Not again at every result: after an hour, and then a hour again.
    await scene.fail(start, 1, 3)
    assert await _rows(scene) == 1
    await scene.age_log(110)
    await scene.fail(start, 4, 6)
    assert await _rows(scene) == 2
    await _exhaust(scene)

    wire.dead.clear()
    await scene.age_log(110)
    await scene.fail(start, 7, 9)
    assert wire.told() == ["down"]
    assert not (await _latest(scene)).is_resend
    await scene.report(scene.agents[0], start + timedelta(minutes=10), True)
    assert wire.told() == ["down", "up"]


async def _latest(scene: Scene) -> NotificationLog:
    result = await scene.db.execute(
        select(NotificationLog)
        .where(NotificationLog.alert_id == scene.alert.id)
        .order_by(NotificationLog.decision_seq.desc())
        .limit(1)
    )
    return result.scalar_one()


async def test_an_outage_is_told_to_one_that_failed_though_another_was_sent_it(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await second_provider(scene)
    start = utc_now() - timedelta(minutes=20)
    wire.dead.add(FIRST)
    await scene.fail(start, 0, 0)
    await _exhaust(scene)
    wire.dead.clear()
    await scene.age_log(180)
    await scene.fail(start, 1, 3)

    assert wire.told(FIRST) == ["down"]
    assert wire.told(SECOND) == ["down"]


async def test_the_end_of_an_outage_whose_delivery_failed_is_not_told(
    db: AsyncSession, wire: Wire
) -> None:
    """The recovery is decided while the outage is still being tried."""
    scene = await make_scene(db)
    start = utc_now() - timedelta(minutes=20)
    wire.dead.add(FIRST)
    await scene.fail(start, 0, 0)
    await scene.report(scene.agents[0], start + timedelta(minutes=1), True)
    await _exhaust(scene)
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(minutes=60))
    assert wire.told() == []

    await scene.fail(start, 2, 2)
    assert wire.told() == ["down"]


async def test_a_rate_limited_outage_is_told_when_its_window_has_room(
    db: AsyncSession, wire: Wire
) -> None:
    """One notification an hour, three checks down at once: each hour tells one
    more, and no result queues a notification into a full window."""
    scene = await make_scene(db)
    scene.provider.rate_limit_count = 1
    scene.provider.rate_limit_window_minutes = 60
    others = [
        make_check(agent_id=scene.agents[0].id, display_name=f"other-{n}")
        for n in range(2)
    ]
    db.add_all(others)
    await db.flush()
    for other in others:
        await AlertCoreService.add_check(db, scene.alert.id, other.id)
    checks = [scene.check, *others]
    start = utc_now() - timedelta(minutes=30)

    async def all_fail(minute: int) -> None:
        for check in checks:
            at = start + timedelta(minutes=minute)
            await scene.report(scene.agents[0], at, False, check=check)

    await all_fail(0)
    assert await _rows(scene) == 3
    for hour in range(1, 5):
        await all_fail(3 * hour - 2)
        await all_fail(3 * hour - 1)
        assert await _rows(scene) == min(2 + hour, 5), hour
        await scene.age_log(61)

    assert wire.told() == ["down"] * 3
    assert len({context.check_name for _, context in wire.got}) == 3


# --- a failed delivery that somebody received, or may have ---------------------


@pytest.mark.parametrize("refused", ["", "gone@"], ids=["control", "one-refused"])
async def test_an_outage_some_recipients_got_is_told_once_and_so_is_its_end(
    db: AsyncSession, refused: str
) -> None:
    scene = await make_scene(db)
    mail = MailServer(refused=refused)
    start = utc_now() - timedelta(minutes=20)
    async with listening(mail) as port:
        scene.provider.provider_type = "email"
        scene.provider.config = {
            "hostname": "127.0.0.1",
            "port": port,
            "security": "none",
            "from_email": "from@example.test",
            "to_email": "good@example.test, gone@example.test",
        }
        await db.flush()
        for hour in range(3):
            await scene.fail(start, hour * 2, hour * 2 + 1)
            await scene.age_log(61)
        assert (await _latest(scene)).status == ("failed" if refused else "sent")
        await scene.report(scene.agents[0], start + timedelta(minutes=10), True)

    assert len(mail.messages) == 2


async def test_an_outage_answered_too_late_is_tried_out_then_not_told_again(
    db: AsyncSession, wire: Wire
) -> None:
    """The five attempts of one notification, and nothing after them but the
    recovery."""
    scene = await make_scene(db)
    start = utc_now() - timedelta(minutes=20)
    wire.late.add(FIRST)
    await scene.fail(start, 0, 0)
    await _exhaust(scene)
    assert (await _latest(scene)).status == "failed"
    for hour in range(3):
        await scene.age_log(61)
        await scene.fail(start, hour + 1, hour + 1)
        await _exhaust(scene)
    assert wire.told() == ["down"] * 5

    wire.late.clear()
    await scene.report(scene.agents[0], start + timedelta(minutes=10), True)
    assert wire.told() == ["down"] * 5 + ["up"]


async def test_a_later_refused_attempt_does_not_take_back_that_one_may_have_arrived(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    start = utc_now() - timedelta(minutes=20)
    wire.late.add(FIRST)
    await scene.fail(start, 0, 0)
    wire.late.clear()
    wire.dead.add(FIRST)
    await _exhaust(scene)
    wire.dead.clear()
    await scene.age_log(61)
    await scene.fail(start, 1, 2)
    await scene.report(scene.agents[0], start + timedelta(minutes=3), True)

    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("taken", ["late", "dead"])
async def test_a_failed_delivery_that_may_have_arrived_counts_towards_the_limit(
    db: AsyncSession, wire: Wire, taken: str
) -> None:
    scene = await make_scene(db)
    scene.provider.rate_limit_count = 1
    scene.provider.rate_limit_window_minutes = 600
    other = make_check(agent_id=scene.agents[0].id, display_name="other")
    db.add(other)
    await db.flush()
    await AlertCoreService.add_check(db, scene.alert.id, other.id)
    start = utc_now() - timedelta(minutes=20)
    getattr(wire, taken).add(FIRST)
    await scene.fail(start, 0, 0)
    await _exhaust(scene)
    getattr(wire, taken).clear()
    sent = len(wire.got)
    await scene.report(scene.agents[0], start, False, check=other)

    assert len(wire.got) - sent == (0 if taken == "late" else 1)


async def test_a_row_sent_before_it_was_recorded_who_received_it_counts_as_told(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    start = utc_now() - timedelta(minutes=20)
    await scene.fail(start, 0, 0)
    row = await _latest(scene)
    assert row.reached is True
    row.reached = None
    await db.flush()
    await scene.age_log(120)
    await scene.fail(start, 1, 2)
    await scene.report(scene.agents[0], start + timedelta(minutes=3), True)

    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("dead", [FIRST, SECOND])
async def test_an_outage_past_the_log_retention_stays_told(
    db: AsyncSession, wire: Wire, dead: str
) -> None:
    """One provider was sent it and the other failed, whichever was decided
    last: the other is told, and neither again."""
    scene = await make_scene(db)
    await second_provider(scene)
    start = utc_now() - timedelta(minutes=20)
    wire.dead.add(dead)
    await scene.fail(start, 0, 0)
    await _exhaust(scene)
    await scene.age_log(60 * 24 * 91)
    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=90))
    wire.dead.clear()
    await scene.fail(start, 1, 3)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], ["down"])
    await scene.report(scene.agents[0], start + timedelta(minutes=5), True)

    assert sorted(wire.told()) == ["down", "down", "up", "up"]


async def test_what_never_arrived_uses_up_no_resend(
    db: AsyncSession, wire: Wire
) -> None:
    """A provider down for five hours, then back: the outage, and its three reminders."""
    scene = await make_scene(db, alert={"resend_interval_minutes": 5, "max_resends": 3})
    wire.dead.add(FIRST)
    start = utc_now() - timedelta(minutes=600)

    async def go_on(first: int, last: int) -> None:
        for tick in range(first, last):
            at = start + timedelta(minutes=5 * tick)
            await scene.report(scene.agents[0], at, False)
            await _exhaust(scene)
            # The attempts of one that failed take most of an hour.
            await scene.age_log(60)

    await go_on(0, 5)
    assert wire.told() == []
    wire.dead.clear()
    await go_on(5, 15)
    rows = await db.scalars(
        select(NotificationLog.resend_count).order_by(NotificationLog.decision_seq)
    )
    assert wire.told() == ["down"] * 4
    assert list(rows) == [0] * 6 + [1, 2, 3]


# --- the silence alerts -------------------------------------------------------


@pytest.mark.parametrize("trigger", ["no_data", "agent_offline"])
async def test_a_silence_begun_with_its_provider_disabled_is_told_once_enabled(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await _silent(db, trigger)
    await _enable(scene, False)
    await _silence_pass(scene)
    await _silence_pass(scene)
    assert (wire.told(), await _rows(scene)) == ([], 1)
    await _enable(scene, True)
    await _silence_pass(scene)
    await _silence_pass(scene)

    assert wire.told() == ["down"]


@pytest.mark.parametrize("trigger", ["no_data", "agent_offline"])
async def test_a_silence_whose_delivery_failed_is_told_late_once(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await _silent(db, trigger)
    wire.dead.add(FIRST)
    await _silence_pass(scene)
    await _exhaust(scene)
    wire.dead.clear()
    await _silence_pass(scene)
    assert (wire.told(), await _rows(scene)) == ([], 1)
    await scene.age_log(110)
    await _silence_pass(scene)
    await _silence_pass(scene)

    assert wire.told() == ["down"]


@pytest.mark.parametrize("trigger", ["no_data", "agent_offline"])
async def test_a_silence_that_ended_untold_is_told_neither_start_nor_end(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await _silent(db, trigger)
    (agent,) = scene.agents
    await _enable(scene, False)
    await _silence_pass(scene)
    await _enable(scene, True)
    await scene.age_log(1)
    agent.last_seen = utc_now()
    await scene.store(agent, utc_now(), True)
    await _silence_pass(scene)
    await _silence_pass(scene)

    assert wire.told() == []
    assert (await _latest(scene)).status == "suppressed"


async def test_a_silence_pass_tells_late_no_more_than_the_window_takes(
    db: AsyncSession, wire: Wire
) -> None:
    """One notification an hour, four checks silent at once: each hour's pass
    queues one more."""
    scene = await _silent(db, "no_data")
    scene.provider.rate_limit_count = 1
    scene.provider.rate_limit_window_minutes = 60
    others = [
        make_check(agent_id=scene.agents[0].id, display_name=f"other-{n}")
        for n in range(3)
    ]
    for other in others:
        other.created_at = scene.check.created_at
    db.add_all(others)
    await db.flush()
    db.add_all(
        make_alert_check_mapping(alert_id=scene.alert.id, check_id=other.id)
        for other in others
    )
    await _silence_pass(scene)
    assert await _rows(scene) == 4
    for hour in range(1, 5):
        await scene.age_log(61)
        await _silence_pass(scene)
        await _silence_pass(scene)
        assert await _rows(scene) == 4 + min(hour, 3), hour

    assert len({context.check_name for _, context in wire.got}) == 4


async def _silent(db: AsyncSession, trigger: str) -> Scene:
    """A check with no result for a day, its agent online for a no_data alert
    and offline for an agent_offline one."""
    scene = await make_scene(
        db, alert={"trigger_type": trigger, "trigger_config": {"missed_intervals": 3}}
    )
    scene.check.created_at = utc_now() - timedelta(days=1)
    if trigger == "agent_offline":
        scene.agents[0].last_seen = utc_now() - timedelta(hours=3)
    await db.flush()
    return scene


async def _silence_pass(scene: Scene) -> None:
    await scene.db.flush()
    await SilenceAlertCoreService.evaluate(scene.db)
    await deliver_in(scene.db)
