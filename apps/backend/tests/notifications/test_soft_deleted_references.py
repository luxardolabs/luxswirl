"""The session hides soft-deleted alerts and providers (app/db/soft_delete.py);
the reads that must still see them say include_deleted.

- delivery claims a row whose alert was deleted after it was decided, and
  suppresses it rather than failing on a missing alert;
- the notification log is a history: a row whose alert or provider was deleted
  since still lists, and still counts;
- an alert's live providers leave out a deleted provider's mapping;
- a snooze of a deleted alert's pair is not found.
"""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.enum_model import NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
    make_notification_log,
    make_notification_provider,
)
from fixtures.outbox import attach_providers, deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_CONTEXT = NotificationContext(
    check_name="web",
    check_type="http",
    target="https://example.test",
    agent_id=None,
    status="error",
)


async def _send_ok(self, context: NotificationContext) -> bool:
    return True


# "cold": the claim reads the deleted alert from the database, not from a
# session that already holds it.
@pytest.mark.parametrize("cold", [False, True])
async def test_an_alert_deleted_before_delivery_is_suppressed(
    db: AsyncSession, cold: bool
) -> None:
    alert = make_alert()
    provider = make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    await attach_providers(db, alert.id, [provider.id])
    rows = await NotificationCoreService.queue_notifications(
        db,
        [provider.id],
        _CONTEXT,
        alert_id=alert.id,
        check_result_id=None,
        check_result_timestamp=None,
    )
    alert.soft_delete()
    await db.flush()
    row_id = rows[0].id
    if cold:
        db.expunge_all()

    with patch(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send",
        _send_ok,
    ):
        # Claimed and suppressed: nothing is sent.
        assert await deliver_in(db) == 0
    row = await db.get(NotificationLog, row_id, populate_existing=True)

    assert row is not None
    assert (row.status, row.error_message) == (
        NotificationStatus.SUPPRESSED,
        "Alert is disabled",
    )


async def test_the_log_lists_rows_of_a_deleted_alert_and_provider(
    db: AsyncSession,
) -> None:
    alert = make_alert(name=f"gone-{uuid4().hex[:8]}")
    provider = make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=None,
        )
    )
    alert.soft_delete()
    provider.soft_delete()
    await db.flush()

    rows, total = await NotificationLogCRUD.get_logs_paginated(db, alert_id=alert.id)

    assert total == 1
    assert [r.alert_name for r in rows] == [alert.name]
    providers = await NotificationLogCRUD.get_all_providers_for_dropdown(db)
    assert provider.id in [p[0] for p in providers]
    alerts = await NotificationLogCRUD.get_all_alerts_for_dropdown(db)
    assert alert.id in [a[0] for a in alerts]


async def test_live_providers_leave_out_a_deleted_one(db: AsyncSession) -> None:
    alert = make_alert()
    live = make_notification_provider()
    gone = make_notification_provider()
    db.add_all([alert, live, gone])
    await db.flush()
    await attach_providers(db, alert.id, [live.id, gone.id])
    gone.deleted_at = utc_now()
    await db.flush()

    mappings = await AlertCRUD.list_active_notif_mappings_for_alert(db, alert.id)

    assert [m.notification_provider.id for m in mappings] == [live.id]


async def test_a_snooze_of_a_deleted_alerts_pair_is_not_found(
    db: AsyncSession,
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    alert = make_alert()
    db.add_all([check, alert])
    await db.flush()
    db.add(make_alert_check_mapping(alert_id=alert.id, check_id=check.id))
    alert.soft_delete()
    await db.flush()

    with pytest.raises(NotFoundException):
        await AlertCoreService.snooze_alert_check(db, alert.id, check.id)
