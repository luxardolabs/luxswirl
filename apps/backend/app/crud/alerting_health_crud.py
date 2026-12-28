"""
Alerting health CRUD - what says whether alerting would tell anybody.
"""

from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.alert_notification_mapping_model import AlertNotificationMapping
from app.models.check_model import Check
from app.models.enum_model import AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider

# Keeps two requests from each making the starter alerts the other makes.
_STARTERS_LOCK_KEY = 4_102_666_708


class Snooze(NamedTuple):
    """An alert held back for a check."""

    alert_id: UUID
    alert_name: str
    check_id: UUID
    check_name: str
    until: datetime


class AlertingHealthCRUD:
    """Database queries for the reading of alerting's own health."""

    @staticmethod
    async def hold_starters(db: AsyncSession) -> None:
        """Have one transaction at a time make starter alerts, until it ends."""
        await db.execute(select(func.pg_advisory_xact_lock(_STARTERS_LOCK_KEY)))

    @staticmethod
    async def alerts(db: AsyncSession) -> list[Alert]:
        """Every alert, those about LuxSwirl itself too, with its checks' rows."""
        # unbounded-reads: operator-defined alert rules, read whole to say what none covers
        rows = await db.scalars(
            select(Alert)
            .options(selectinload(Alert.check_mappings))
            .order_by(Alert.name, Alert.id)
        )
        return list(rows.all())

    @staticmethod
    async def triggers(db: AsyncSession) -> set[AlertTriggerType | None]:
        """The triggers the install's alerts have, enabled or not."""
        # unbounded-reads: DISTINCT over a closed set of triggers
        rows = await db.scalars(select(Alert.trigger_type).distinct())
        return set(rows.all())

    @staticmethod
    async def telling_alert_ids(db: AsyncSession) -> set[UUID]:
        """The alerts with a provider that is on."""
        # unbounded-reads: at most one row an alert
        rows = await db.scalars(
            select(AlertNotificationMapping.alert_id)
            .join(
                NotificationProvider,
                NotificationProvider.id
                == AlertNotificationMapping.notification_provider_id,
            )
            .where(
                AlertNotificationMapping.is_enabled.is_(True),
                NotificationProvider.is_enabled.is_(True),
            )
            .distinct()
        )
        return set(rows.all())

    @staticmethod
    async def snoozes(db: AsyncSession, *, now: datetime, limit: int) -> list[Snooze]:
        """The snoozes that hold now, the first to end first."""
        rows = await db.execute(
            select(
                Alert.id,
                Alert.name,
                Check.id,
                Check.display_name,
                AlertCheckMapping.snoozed_until,
            )
            .join(Alert, Alert.id == AlertCheckMapping.alert_id)
            .join(Check, Check.id == AlertCheckMapping.check_id)
            .where(AlertCheckMapping.snoozed_until > now, Alert.is_enabled.is_(True))
            .order_by(AlertCheckMapping.snoozed_until, Check.id)
            .limit(limit)
        )
        return [
            Snooze(alert_id, alert_name, check_id, check_name, until)
            for alert_id, alert_name, check_id, check_name, until in rows.all()
            if until is not None
        ]

    @staticmethod
    async def counts_since(db: AsyncSession, since: datetime) -> dict[str, int]:
        """The notifications decided since, by what became of them."""
        # unbounded-reads: GROUP BY status, an enum of 8 members
        rows = await db.execute(
            select(NotificationLog.status, func.count())
            .where(NotificationLog.sent_at >= since)
            .group_by(NotificationLog.status)
        )
        return {str(NotificationStatus(status)): count for status, count in rows.all()}

    @staticmethod
    async def noisiest(
        db: AsyncSession, since: datetime, *, limit: int
    ) -> list[tuple[UUID, str, int]]:
        """The checks the most notifications were sent about since, the most first."""
        count = func.count(NotificationLog.id)
        rows = await db.execute(
            select(Check.id, Check.display_name, count)
            .join(Check, Check.id == NotificationLog.check_id)
            .where(
                NotificationLog.sent_at >= since,
                NotificationLog.status == NotificationStatus.SENT,
            )
            .group_by(Check.id, Check.display_name)
            .order_by(count.desc(), Check.display_name)
            .limit(limit)
        )
        return [(check_id, name, sent) for check_id, name, sent in rows.all()]
