"""A heartbeat that a group's key made is told of once, through the alerts about LuxSwirl
itself, and nothing of it is resent or ends."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest
from app.core.alert_state import NEW_HEARTBEATS
from app.core.datetime_utils import utc_now
from app.models.notification_log_model import NotificationLog
from app.services.core.heartbeat_group_news_core_service import (
    HeartbeatGroupNewsCoreService,
)
from app.services.core.notification_core_service import notification_from_payload
from app.services.core.platform_watch_core_service import watch_platform
from fixtures.heartbeat_groups import make_group, the_jobs_machine
from fixtures.heartbeats import make_heartbeat, watch_all
from fixtures.outbox import decide_in, deliver_in
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _watched(db: AsyncSession) -> None:
    await watch_all(db, trigger_type="platform_health", trigger_config={})


async def _call(path: str, *names: str) -> None:
    async with the_jobs_machine() as http:
        for name in names:
            assert (await http.post(f"{path}/{name}?create=1")).status_code == 200


async def _told(db: AsyncSession) -> list[NotificationLog]:
    rows = await db.scalars(select(NotificationLog).order_by(NotificationLog.sent_at))
    return list(rows)


async def test_a_groups_new_heartbeats_are_one_notification(db: AsyncSession) -> None:
    await _watched(db)
    _, backups = await make_group(db)
    _, updates = await make_group(db, "updates")
    await _call(backups, "web07", "web08")
    await _call(updates, "db1")
    await make_heartbeat(db, display_name="made by hand")

    now = utc_now()
    first = await HeartbeatGroupNewsCoreService.tell(db, now)
    again = await HeartbeatGroupNewsCoreService.tell(db, now + timedelta(days=2))

    assert (first, again) == (2, 0)
    rows = await _told(db)
    assert {row.notification_hash for row in rows} == {NEW_HEARTBEATS}
    said = {}
    for row in rows:
        assert row.payload is not None
        context = notification_from_payload(row.payload)
        said[context.check_name] = context
    assert said.keys() == {"backups", "updates"}
    assert said["backups"].subject.startswith(
        "🆕 NEW HEARTBEAT: backups - web07, web08"
    )
    assert "mistyped name" in said["backups"].headline
    # Nothing holds it back, and the log names the group.
    await deliver_in(db)
    assert {row.status for row in await _told(db)} != {"suppressed"}
    async with web_client_as(db, "viewer") as client:
        log = await client.get("/notification-logs")
    assert "backups" in log.text


async def test_many_names_are_counted_and_not_listed(db: AsyncSession) -> None:
    await _watched(db)
    _, path = await make_group(db)
    await _call(path, *(f"web{n:02}" for n in range(12)), "z" * 200)

    await HeartbeatGroupNewsCoreService.tell(db, utc_now())

    (row,) = await _told(db)
    assert row.payload is not None
    detail = notification_from_payload(row.payload).detail or ""
    assert "web09 and 3 more" in detail
    assert "web10" not in detail


async def test_with_nobody_to_tell_it_is_no_news_later(db: AsyncSession) -> None:
    _, path = await make_group(db)
    await _call(path, "web07")
    assert await HeartbeatGroupNewsCoreService.tell(db, utc_now()) == 1

    await _watched(db)

    assert await HeartbeatGroupNewsCoreService.tell(db, utc_now()) == 0
    await decide_in(db)
    assert await _told(db) == []


async def test_the_watchs_job_tells_it(db: AsyncSession, worker_db: None) -> None:
    await _watched(db)
    _, path = await make_group(db)
    await db.commit()
    await _call(path, "web07")

    counts = await watch_platform()

    assert counts["errors"] == 0
    rows = await _told(db)
    assert [row.notification_hash for row in rows] == [NEW_HEARTBEATS]
    assert isinstance(rows[0].id, UUID)
