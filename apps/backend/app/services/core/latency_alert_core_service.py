"""
Latency alerts - one event told once, when a check fails past a latency limit.

A run slower than its check's `latency_fail_ms` is a failure, which a status alert
tells of, and a latency a Latency Threshold alert with a number of its own would tell
of besides.
"""

from collections.abc import Iterable
from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import OUTAGE_TRIGGERS
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AlertTriggerType
from app.schemas.check_outage_schema import CheckView, failed_for_latency
from app.services.core.check_outage_core_service import CheckOutageCoreService
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService


def goes_by_own_limit(alert: Alert) -> bool:
    """Whether a latency alert is set to each check's own limit."""
    return alert.trigger_type == AlertTriggerType.THRESHOLD and bool(
        (alert.trigger_config or {}).get("check_limit")
    )


def outages_first[Held](
    covering: Iterable[tuple[Alert, Held]],
) -> list[tuple[Alert, Held]]:
    """The alerts on a check in the order they are judged in: those that tell of an
    outage first, since a latency alert goes by what they told (`told_as_down`)."""
    return sorted(
        covering, key=lambda each: each[0].trigger_type not in OUTAGE_TRIGGERS
    )


class LatencyAlertCoreService:
    """Decides which alert tells of a run that failed for its latency."""

    @staticmethod
    async def told_as_down(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        view: CheckView,
    ) -> bool:
        """Whether the latency the alert would tell of is of a run that failed for it,
        and everyone it notifies was told of that outage as one, or is about to be: by
        a notice of an agent that still reports and has not passed since."""
        if alert.trigger_type != AlertTriggerType.THRESHOLD:
            return False
        worst = view.worst(alert.trigger_config)
        if worst is None or not failed_for_latency(worst):
            return False
        providers = {
            mapping.notification_provider.id
            for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert.id
            )
            if mapping.notification_provider.is_enabled
        }
        told = await NotificationLogCRUD.outages_told(db, check.id, providers)
        if {row.notification_provider_id for row in told} != providers:
            return False
        # A covered agent reports, too.
        reporting = {
            result.agent_id
            for result in await CheckOutageCoreService.reporting(
                db, check, check_result, replace(view, away=frozenset())
            )
        }
        for row in told:
            agent_id = MaintenanceHoldCoreService.found_by(row)
            at = row.check_result_timestamp
            if (
                agent_id not in reporting
                or agent_id is None
                or at is None
                or await AlertCRUD.passed_since(db, check.id, agent_id, at)
            ):
                return False
        return True
