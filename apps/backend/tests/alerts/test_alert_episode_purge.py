"""The purge keeps an alert's last word on a subject only while it can still
decide something: a live alert whose notifications make an episode, and a check
or agent that still exists. An SSL expiry alert judges a certificate across the
agents that report it, so agents that see two do not repeat its warning."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.check_model import Check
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
from sqlalchemy import delete, func, select, update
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
    def __init__(
        self, db: AsyncSession, agents: list[Any], check: Any, alert: Any
    ) -> None:
        self.db = db
        self.agents = agents
        self.check = check
        self.alert = alert
        self.at = utc_now() - timedelta(hours=1)

    async def ssl(self, days: int | None, who: int = 0) -> None:
        self.at += timedelta(seconds=30)
        result = make_check_result(
            check_id=self.check.id,
            agent_id=self.agents[who].id,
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

    async def status(self, success: bool, who: int = 0) -> None:
        self.at += timedelta(seconds=30)
        result = make_check_result(
            check_id=self.check.id,
            agent_id=self.agents[who].id,
            success=success,
            latency_ms=10.0,
            timestamp=self.at,
        )
        self.db.add(result)
        await self.db.flush()
        await AlertEvaluationCoreService.evaluate_check_result(self.db, result)
        await deliver_in(self.db)


async def _scene(
    db: AsyncSession, *, agents: int = 1, mode: str = "manual", **alert: Any
) -> Scene:
    made = [make_agent() for _ in range(agents)]
    db.add_all(made)
    await db.flush()
    check = make_check(
        agent_id=made[0].id,
        assignment_mode=mode,
        agent_selector=(
            {"agent_ids": [a.agent_name for a in made]} if mode != "manual" else None
        ),
    )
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
    return Scene(db, made, check, alert_row)


def told(sent: list[NotificationContext]) -> list[str]:
    return ["up" if c.is_recovery else "down" for c in sent]


# --- control -------------------------------------------------------------------


async def test_control_one_agent_steady_band_is_announced_once(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    scene = await _scene(db, notify_on_recovery=False, **SSL)
    await scene.ssl(20)
    await scene.ssl(20)
    await scene.ssl(20)

    assert told(sent) == ["down"]


# --- SSL cleared row: agents that see different certificates --------------------


async def test_ssl_two_agents_seeing_two_certificates_announce_once_recovery_off(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """A replicate HTTPS check during a rolling renewal: agent 0 reaches an
    edge with the renewed certificate (365 days), agent 1 one still serving
    the old one (20 days). With recovery notifications off, nothing about the
    check's certificate changes between rounds, so the alert should announce
    the expiry once (as it did before the cleared row). Each renewed result now
    writes a suppressed `ssl:ok` row, so each in-band result of the other agent
    is a "new" state and its expiry warning is sent again, every round."""
    scene = await _scene(
        db, agents=2, mode="replicate", notify_on_recovery=False, **SSL
    )
    for _ in range(4):
        await scene.ssl(20, who=1)
        await scene.ssl(365, who=0)

    assert told(sent) == ["down"]


async def test_ssl_two_agents_seeing_two_certificates_tell_one_warning_and_one_end(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """The same renewal with recovery notifications on: one warning while either
    agent sees the old certificate, one end once both see the new one."""
    scene = await _scene(db, agents=2, mode="replicate", notify_on_recovery=True, **SSL)
    for _ in range(4):
        await scene.ssl(20, who=1)
        await scene.ssl(365, who=0)
    assert told(sent) == ["down"]

    await scene.ssl(365, who=1)
    await scene.ssl(365, who=0)

    assert told(sent) == ["down", "up"]


# --- purge: a deleted check's rows are kept past retention forever ------------------


async def test_a_deleted_checks_rows_are_purged_at_retention(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """The check is deleted, so its rows can decide no notification any more
    (`notification_logs.check_id` has no foreign key): the purge takes them at
    the retention."""
    scene = await _scene(db, notify_on_recovery=True)
    await scene.status(False)
    await scene.status(True)
    check_id = scene.check.id
    await db.execute(delete(Check).where(Check.id == check_id))
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.alert_id == scene.alert.id)
        .values(sent_at=utc_now() - timedelta(days=400))
    )
    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=90))

    left = await db.scalar(
        select(func.count())
        .select_from(NotificationLog)
        .where(NotificationLog.check_id == check_id)
    )
    assert left == 0


async def _aged_episode(db: AsyncSession) -> Any:
    """A live outage alert's down then up on a check, every row 400 days old."""
    scene = await _scene(db, notify_on_recovery=True)
    await scene.status(False)
    await scene.status(True)
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.alert_id == scene.alert.id)
        .values(sent_at=utc_now() - timedelta(days=400))
    )
    return scene


async def _left(db: AsyncSession, scene: Any) -> int:
    return await db.scalar(
        select(func.count())
        .select_from(NotificationLog)
        .where(NotificationLog.check_id == scene.check.id)
        .execution_options(include_deleted=True)
    )


async def test_control_a_live_alerts_last_word_is_kept(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    scene = await _aged_episode(db)

    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=90))

    assert await _left(db, scene) == 1


async def test_a_deleted_alerts_rows_are_purged_at_retention(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """A soft-deleted alert decides nothing: the soft-delete hook keeps it out
    of the purge's alert subquery, so its rows go at the retention."""
    scene = await _aged_episode(db)
    scene.alert.deleted_at = utc_now()
    await db.flush()

    await NotificationLogCRUD.delete_older_than(db, utc_now() - timedelta(days=90))

    assert await _left(db, scene) == 0
