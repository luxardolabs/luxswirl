"""Each provider of an alert is told of an outage by itself: what the others were sent,
refused or are owed changes nothing for it."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.enum_model import NotificationStatus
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
from fixtures.outbox import deliver_in
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _start() -> datetime:
    return utc_now() - timedelta(minutes=30)


async def _refuse(db: AsyncSession, provider_id: UUID) -> None:
    """The provider's newest notification as a 404 or a refused login leaves it: failed
    at once, never tried again."""
    newest = (
        select(NotificationLog.id)
        .where(NotificationLog.notification_provider_id == provider_id)
        .order_by(NotificationLog.decision_seq.desc())
        .limit(1)
        .scalar_subquery()
    )
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.id == newest)
        .values(
            status=NotificationStatus.FAILED,
            delivered_at=utc_now(),
            next_attempt_at=None,
        )
    )


async def _rows(db: AsyncSession, provider_id: UUID) -> list[tuple[str, int]]:
    """The provider's notifications: each one's status and number."""
    rows = await db.execute(
        select(NotificationLog.status, NotificationLog.resend_count)
        .where(NotificationLog.notification_provider_id == provider_id)
        .order_by(NotificationLog.decision_seq)
    )
    return [(str(status), number) for status, number in rows]


async def _one_refused(
    db: AsyncSession, wire: Wire, **scene_over: Any
) -> tuple[Scene, UUID, datetime]:
    """An outage one provider was told of and the other refused, which works again."""
    scene = await make_scene(db, **scene_over)
    second = await second_provider(scene)
    wire.dead.add(SECOND)
    start = _start()
    await scene.fail(start, 0, 0)
    await _refuse(db, second.id)
    wire.dead.clear()
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], [])
    return scene, second.id, start


@pytest.mark.parametrize("max_resends", [None, 1])
async def test_the_others_reminders_do_not_use_up_its_own(
    db: AsyncSession, wire: Wire, max_resends: int | None
) -> None:
    """One is out for all of the first notice's five attempts, then works."""
    scene = await make_scene(
        db, alert={"resend_interval_minutes": 30, "max_resends": max_resends}
    )
    second = await second_provider(scene)
    wire.dead.add(SECOND)
    start = _start()
    await scene.fail(start, 0, 0)
    for minutes in (1, 4, 15):
        await deliver_in(db, now=utc_now() + timedelta(minutes=minutes))
    await scene.age_log(31)
    await scene.fail(start, 1, 1)
    assert wire.told(FIRST) == ["down"] * 2
    await deliver_in(db, now=utc_now() + timedelta(minutes=50))
    assert await _rows(db, second.id) == [("failed", 0)]
    wire.dead.clear()
    for n in range(2, 8):
        await scene.age_log(180)
        await scene.fail(start, n, n)
    assert wire.told(SECOND) == ["down"] * (6 if max_resends is None else 2)
    assert wire.told(FIRST) == ["down"] * (8 if max_resends is None else 2)


async def test_by_count_too(db: AsyncSession, wire: Wire) -> None:
    scene, second, start = await _one_refused(
        db, wire, alert={"max_resends": 2}, resend_notification_after=1
    )
    await scene.fail(start, 1, 2)
    assert wire.told(FIRST) == ["down"] * 3
    assert wire.told(SECOND) == ["down"] * 2
    await scene.fail(start, 3, 9)
    assert wire.told(SECOND) == ["down"] * 3
    assert wire.told(FIRST) == ["down"] * 3
    assert await _rows(db, second) == [
        ("failed", 0),
        ("sent", 0),
        ("sent", 1),
        ("sent", 2),
    ]


async def test_a_first_notice_owed_goes_with_the_next_another_is_sent(
    db: AsyncSession, wire: Wire
) -> None:
    scene, second, start = await _one_refused(db, wire, resend_notification_after=3)
    await scene.fail(start, 1, 2)
    assert wire.told(SECOND) == []
    await scene.fail(start, 3, 3)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"] * 2, ["down"])
    assert await _rows(db, second) == [("failed", 0), ("sent", 0)]


async def test_an_alert_that_never_resends_tells_each_provider_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene, _, start = await _one_refused(db, wire)
    await scene.age_log(61)
    await scene.fail(start, 1, 4)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], ["down"])
    await scene.report(scene.agents[0], start + timedelta(minutes=5), True)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down", "up"], ["down", "up"])


@pytest.mark.parametrize("interval", [None, 30])
async def test_one_put_on_the_alert_during_the_outage_is_told_with_the_reminders(
    db: AsyncSession, wire: Wire, interval: int | None
) -> None:
    scene = await make_scene(
        db, alert={"resend_interval_minutes": interval, "max_resends": 0}
    )
    start = _start()
    await scene.fail(start, 0, 1)
    await second_provider(scene)
    await scene.fail(start, 2, 3)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], [])
    await scene.age_log(31)
    await scene.fail(start, 4, 6)
    assert wire.told(FIRST) == ["down"]
    assert wire.told(SECOND) == ([] if interval is None else ["down"])


async def test_a_reminder_counts_from_when_the_last_arrived(
    db: AsyncSession, wire: Wire
) -> None:
    """The first notice took forty minutes to arrive: its reminder is not due at once."""
    scene = await make_scene(db, alert={"resend_interval_minutes": 30})
    start = _start()
    await scene.fail(start, 0, 0)
    await db.execute(
        update(NotificationLog).values(
            sent_at=utc_now() - timedelta(minutes=45),
            delivered_at=utc_now() - timedelta(minutes=5),
        )
    )
    await scene.fail(start, 1, 1)
    assert wire.told() == ["down"]
    await scene.age_log(26)
    await scene.fail(start, 2, 2)
    assert wire.told() == ["down"] * 2


async def test_a_purge_of_the_log_forgets_nobodys_first_notice(
    db: AsyncSession, wire: Wire
) -> None:
    """In an outage longer than the log is kept, a provider's last word can be older than
    another's reminders."""
    scene = await make_scene(
        db, alert={"resend_interval_minutes": 30, "max_resends": 2}
    )
    second = await second_provider(scene)
    start = _start()
    await scene.fail(start, 0, 0)
    wire.dead.add(SECOND)
    await scene.age_log(31)
    await scene.fail(start, 1, 1)
    await _refuse(db, second.id)
    await scene.age_log(60 * 24 * 100)
    await scene.fail(start, 2, 2)
    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=90))
    assert (await _rows(db, second.id))[0] == ("sent", 0)
    await _refuse(db, second.id)
    wire.dead.clear()
    for n in range(3, 8):
        await scene.age_log(61)
        await scene.fail(start, n, n)
    assert wire.told(FIRST) == ["down"] * 3
    assert wire.told(SECOND) == ["down"] * 3
