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
from app.core.datetime_utils import utc_now
from app.core.telemetry import spanned
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AlertTriggerType, AssignmentMode
from app.models.notification_log_model import NotificationLog
from app.schemas.check_outage_schema import CheckView, failed_for_latency
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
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
    @spanned()
    async def told_as_down(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        view: CheckView,
    ) -> bool:
        """Whether the latency the alert would tell of is of a run that failed for it,
        and everyone it notifies was told of that outage as one, or is about to be."""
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
        return all(
            [
                await LatencyAlertCoreService._goes_on(
                    db, check, check_result, view, outage
                )
                for outage in told
            ]
        )

    @staticmethod
    @spanned()
    async def _goes_on(
        db: AsyncSession,
        check: Check,
        check_result: CheckResult,
        view: CheckView,
        outage: NotificationLog,
    ) -> bool:
        """Whether the outage a notice told of is the one `check_result` finds. Not one
        of an agent that has stopped, of a check several run: that says nothing of the
        others. Its alert has recorded its end, or, one that is off the check or snoozed
        now, would not have: then the check's own results say whether it was up since."""
        if check.assignment_mode == AssignmentMode.REPLICATE:
            # A covered agent reports, too.
            reporting = await CheckOutageCoreService.reporting(
                db, check, check_result, replace(view, away=frozenset())
            )
            teller = MaintenanceHoldCoreService.found_by(outage)
            if teller not in {result.agent_id for result in reporting}:
                return False
        if await NotificationLogCRUD.ended_since(db, outage):
            return False
        mapping = await AlertCRUD.get_check_mapping(db, outage.alert_id, check.id)
        until = mapping.snoozed_until if mapping else None
        covering = await AlertCoverageCoreService.alerts_on_check(db, check)
        if not (until and until > utc_now()) and any(
            alert.id == outage.alert_id for alert, _ in covering
        ):
            return True
        since = outage.check_result_timestamp
        return since is not None and (
            await CheckOutageCoreService.first_up_between(
                db, check, since, check_result.timestamp, None, heard_only=True
            )
            is None
        )
