"""
Alert resends - when an outage that goes on is told of again.

Two settings ask for it, and whichever is due first resends: the alert's
`resend_interval_minutes`, by the time since the last notification, and the
check's own `resend_notification_after`, by its failures since. Either starts
both again, and `max_resends` counts them together. It goes to the providers that
can be sent it now (`AlertTellingCoreService.to_remind`), and waits while none can.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AlertTriggerType
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import SendDecision
from app.services.core.alert_telling_core_service import AlertTellingCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert")

# The triggers that tell of a check's failures, which its own setting counts.
_FAILURE_TRIGGERS = frozenset(
    {AlertTriggerType.STATUS_CHANGE, AlertTriggerType.REPEATED_FAILURE}
)


class AlertResendCoreService:
    """Decides whether an alert says again what it last said."""

    @staticmethod
    async def decide(
        db: AsyncSession,
        alert: Alert,
        last_notification: NotificationLog,
        check: Check | None = None,
        check_result: CheckResult | None = None,
    ) -> SendDecision:
        """Same state as last time: resend once one is due, and never past
        `max_resends`. `check` and its `check_result` are the check told of and the
        result judged, for an alert that goes by results."""
        silent = SendDecision(send=False, is_resend=False, resend_count=0)
        by_time = AlertResendCoreService._interval_elapsed(alert, last_notification)
        if not by_time and (
            check is None
            or check_result is None
            or not await AlertResendCoreService._failed_often_enough(
                db, alert, last_notification, check, check_result
            )
        ):
            return silent
        prior_count = last_notification.resend_count or 0
        next_count = prior_count + 1
        if alert.max_resends is not None and next_count > alert.max_resends:
            logger.debug(
                "Max resends reached - skipping notification",
                extra={"max_resends": alert.max_resends, "prior_count": prior_count},
            )
            return SendDecision(send=False, is_resend=True, resend_count=prior_count)
        provider_ids = await AlertTellingCoreService.to_remind(
            db, alert, last_notification, told_only=not by_time
        )
        if not provider_ids:
            return silent
        logger.debug(
            "Resending notification",
            extra={"by_interval": by_time, "resend_count": next_count},
        )
        return SendDecision(
            send=True,
            is_resend=True,
            resend_count=next_count,
            provider_ids=provider_ids,
        )

    @staticmethod
    def _interval_elapsed(alert: Alert, last_notification: NotificationLog) -> bool:
        """Whether the alert has an interval and it passed since the last one."""
        if alert.resend_interval_minutes is None:
            return False
        since = utc_now() - last_notification.sent_at
        return since.total_seconds() / 60 >= alert.resend_interval_minutes

    @staticmethod
    async def _failed_often_enough(
        db: AsyncSession,
        alert: Alert,
        last_notification: NotificationLog,
        check: Check,
        check_result: CheckResult,
    ) -> bool:
        """Whether the result's agent has failed `resend_notification_after` times
        in a row since the last notification, this result the newest.

        Each agent of a check several run is counted on its own, as the alert's
        `consecutive_failures` counts them, so their number does not multiply the
        reminders. A reminder is of an outage somebody was told of: one that
        reached nobody is told late by its own rules (`due_again`, `to_remind`).
        """
        times = check.resend_notification_after
        if (
            not times
            or alert.trigger_type not in _FAILURE_TRIGGERS
            or check_result.success
        ):
            return False
        told_at = last_notification.check_result_timestamp or last_notification.sent_at
        if check_result.timestamp <= told_at:
            return False
        newest = await AlertCRUD.get_recent_results_for_check(
            db,
            check.id,
            times,
            at_or_before=check_result.timestamp,
            agent_id=check_result.agent_id,
        )
        failures = [
            result
            for result in newest
            if not result.success and result.timestamp > told_at
        ]
        return len(failures) == times
