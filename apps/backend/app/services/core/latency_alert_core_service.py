"""
Latency alerts - one event told once, when a check fails past a latency limit.

A run slower than its check's `latency_fail_ms` is a failure, which a status alert
tells of, and a latency a Latency Threshold alert with a number of its own would tell
of besides.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import OUTAGE_TRIGGERS
from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import AlertTriggerType
from app.schemas.check_outage_schema import CheckView, failed_for_latency


class LatencyAlertCoreService:
    """Decides which alert tells of a run that failed for its latency."""

    @staticmethod
    async def told_as_down(
        db: AsyncSession,
        alert: Alert,
        covering: Sequence[Alert],
        check: Check,
        view: CheckView,
    ) -> bool:
        """Whether a latency alert has a run before it that failed for its latency, and
        a status alert on the check tells everyone it notifies that the check is down,
        at the first failure."""
        if alert.trigger_type != AlertTriggerType.THRESHOLD or not any(
            failed_for_latency(result) for result in view.latencies
        ):
            return False
        told: set[UUID] = set()
        for other in covering:
            config = other.trigger_config or {}
            if (
                other.trigger_type in OUTAGE_TRIGGERS
                and "error" in config.get("on_status", ["error"])
                and (config.get("consecutive_failures") or 1) <= 1
                and not await LatencyAlertCoreService._snoozed(db, other, check)
            ):
                told |= await LatencyAlertCoreService._notified(db, other)
        return await LatencyAlertCoreService._notified(db, alert) <= told

    @staticmethod
    async def _snoozed(db: AsyncSession, alert: Alert, check: Check) -> bool:
        mapping = await AlertCRUD.get_check_mapping(db, alert.id, check.id)
        until = mapping.snoozed_until if mapping else None
        return until is not None and until > utc_now()

    @staticmethod
    async def _notified(db: AsyncSession, alert: Alert) -> set[UUID]:
        """The providers an alert's notifications go through now."""
        return {
            mapping.notification_provider.id
            for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert.id
            )
            if mapping.notification_provider.is_enabled
        }
