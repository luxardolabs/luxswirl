"""A certificate renewed out of every band is recorded as the end of its
warning, announced or not, so its next expiry is announced too, however long
later: the log keeps the alert's last row for the check whatever its age."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
)
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SSL = {
    "trigger_type": "ssl_cert_expiry",
    "trigger_config": {"days_thresholds": [30]},
}


@pytest.fixture
def sent() -> Iterator[list[NotificationContext]]:
    contexts: list[NotificationContext] = []

    async def _send(self: Any, context: NotificationContext) -> bool:
        contexts.append(context)
        return True

    with patch(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send", _send
    ):
        yield contexts


class Scene:
    def __init__(self, db: AsyncSession, check: Any, alert: Any, agent: Any) -> None:
        self.db = db
        self.check = check
        self.alert = alert
        self.agent = agent
        self.at = utc_now() - timedelta(hours=1)

    async def ssl(self, days: int) -> None:
        self.at += timedelta(seconds=30)
        result = make_check_result(
            check_id=self.check.id,
            agent_id=self.agent.id,
            success=True,
            timestamp=self.at,
            metrics=json.dumps(
                {"response": {"ssl_certificate": {"days_until_expiration": days}}}
            ),
        )
        self.db.add(result)
        await self.db.flush()
        await AlertEvaluationCoreService.evaluate_check_result(self.db, result)
        await deliver_in(self.db)


async def _scene(db: AsyncSession, **alert: Any) -> Scene:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    alert_row = make_alert(**{"resend_interval_minutes": None, **alert})
    provider = make_notification_provider()
    db.add_all([check, alert_row, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=alert_row.id, check_id=check.id),
            make_alert_notification_mapping(
                alert_id=alert_row.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    return Scene(db, check, alert_row, agent)


def told(sent: list[NotificationContext]) -> list[str]:
    return ["up" if c.is_recovery else "down" for c in sent]


async def _age_and_purge(db: AsyncSession, alert_id: Any) -> None:
    """A year passes: every row is past the log's 90-day retention."""
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.alert_id == alert_id)
        .values(sent_at=utc_now() - timedelta(days=330))
    )
    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=90))


async def test_control_next_years_expiry_is_announced_with_recovery_on(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    scene = await _scene(db, notify_on_recovery=True, **SSL)
    await scene.ssl(20)
    await scene.ssl(365)
    await _age_and_purge(db, scene.alert.id)
    await scene.ssl(20)

    assert told(sent) == ["down", "up", "down"]


async def test_next_years_expiry_is_announced_with_recovery_off(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """An SSL alert without recovery notifications announces the certificate
    in band; it is renewed (nothing recorded: `_note_cleared` covers status
    and threshold alerts only); a year later it is in band again. The old
    `ssl:lte:30` row was past retention, so the purge used to drop it and
    the new expiry was announced. The purge now keeps it as the alert's last
    word on the check, so dedup reads the same band and the next expiry is
    never told."""
    scene = await _scene(db, notify_on_recovery=False, **SSL)
    await scene.ssl(20)
    await scene.ssl(365)
    await _age_and_purge(db, scene.alert.id)
    await scene.ssl(20)

    assert told(sent) == ["down", "down"]
