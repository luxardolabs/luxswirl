"""
Alert resends - who is told, now, of an outage that goes on.

The rule, for each provider of the alert by itself, in one outage:

- First notice. It is owed the outage's first notice from the outage's start until one
  reaches it (`NotificationLog.reached`), whether or not the alert resends: a provider
  that was down, switched off or over its rate limit is told once it can be. One put on
  the alert since is told when a reminder would next be due. Each is told the outage has ended with every other, once anybody was told.
- Reminders. Once told, it is due one when the alert's `resend_interval_minutes` have
  passed, or the check has failed its `resend_notification_after` times in a row, since
  it was last told, whichever is first. Told is when the notice was decided, or when it
  was delivered if that was more than `_LATE` after.
- `max_resends` counts the reminders that reached it, and no other provider's.
- One at a time. While one waits for its delivery (tried again included) nothing more is
  decided for it. One a maintenance window puts off holds up nothing: it gives way to
  what is decided now (`MaintenanceHoldCoreService.over`).
- A delivery that failed for good is followed by another `FAILED_AGAIN_AFTER` after it
  was decided, or after the alert's interval when that is shorter; a first notice still
  owed goes sooner, with the next that any other provider is sent.
- A rate limit with no room, a snooze, a maintenance window and a switched-off provider
  put off what is due, and count for nothing: it is asked again at the outage's next
  result or pass.

So an outage that ended is never announced late, and nothing has to notice that a
provider works again.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import (
    NotificationLogCRUD,
    ProviderStanding,
    Telling,
)
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.schemas.alert_schema import SendDecision
from app.services.core.alert_telling_core_service import AlertTellingCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert")

# The triggers that tell of a check's failures, which its own setting counts.
_FAILURE_TRIGGERS = frozenset(
    {AlertTriggerType.STATUS_CHANGE, AlertTriggerType.REPEATED_FAILURE}
)
# How long after a delivery that failed for good was decided another is: a provider
# that refuses is tried once an hour, not at every result.
FAILED_AGAIN_AFTER = timedelta(hours=1)
# A notice delivered longer than this after it was decided was told when delivered.
_LATE = timedelta(minutes=1)
# The longest rate-limit window read, a year: a longer one stored could overflow.
_LONGEST_WINDOW_MINUTES = 525_600

_SILENT = SendDecision(send=False)


class AlertResendCoreService:
    """Decides which providers are told now of what the alert last told of."""

    @staticmethod
    async def decide(
        db: AsyncSession,
        alert: Alert,
        last_notification: NotificationLog,
        check: Check | None = None,
        check_result: CheckResult | None = None,
    ) -> SendDecision:
        """Same state as `last_notification`, the alert's newest for the subject: who is
        due its first notice or a reminder (see the module). `check` and its
        `check_result` are the check told of and the result judged, for an alert that
        goes by results."""
        standings = await AlertTellingCoreService.standings(
            db, alert, last_notification
        )
        is_outage = AlertTellingCoreService.is_outage(alert, last_notification)
        now = utc_now()
        # One put on the alert since: it is told with the next reminder there would be.
        on_joining = Telling(
            0,
            last_notification.sent_at,
            None,
            last_notification.check_result_timestamp,
        )
        by_count = _Failures(db, alert, check, check_result)
        told: dict[UUID, int] = {}
        owed: list[NotificationProvider] = []
        for provider in await AlertResendCoreService._providers(db, alert):
            standing = standings.get(provider.id)
            if standing is not None and standing.on_the_way:
                continue
            if standing and AlertResendCoreService._failed_lately(alert, standing, now):
                if standing.told is None and is_outage:
                    owed.append(provider)
                continue
            times = standing.times_told if standing else 0
            if standing is not None and standing.told is None:
                # Only an outage is owed: news of another state is not told late.
                due = is_outage
            else:
                since = standing.told if standing and standing.told else on_joining
                due = (alert.max_resends is None or times <= alert.max_resends) and (
                    AlertResendCoreService._interval_passed(alert, since, now)
                    or await by_count.enough_since(since)
                )
            if due and await AlertResendCoreService._has_room(db, provider, now):
                told[provider.id] = times
        if not told:
            return _SILENT
        for provider in owed:
            if await AlertResendCoreService._has_room(db, provider, now):
                told[provider.id] = 0
        logger.debug(
            "Telling of an outage that goes on",
            extra={
                "alert_id": str(alert.id),
                "first_notices": sum(not times for times in told.values()),
                "reminders": sum(bool(times) for times in told.values()),
            },
        )
        return SendDecision(send=True, told=told)

    @staticmethod
    async def with_room(
        db: AsyncSession, alert_id: UUID, decision: SendDecision
    ) -> SendDecision:
        """`decision` as it is recorded, by a pass that decides many before it records
        any: without the providers whose rate limit the ones recorded since took the
        room of. The next pass asks again. A new outage's goes to all."""
        if decision.told is None:
            return decision
        now = utc_now()
        told = {
            mapping.notification_provider.id: decision.told[
                mapping.notification_provider.id
            ]
            for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert_id
            )
            if mapping.notification_provider.id in decision.told
            and await AlertResendCoreService._has_room(
                db, mapping.notification_provider, now
            )
        }
        return SendDecision(send=True, told=told) if told else _SILENT

    @staticmethod
    async def _providers(
        db: AsyncSession, alert: Alert
    ) -> Collection[NotificationProvider]:
        """The alert's providers that are switched on."""
        return [
            mapping.notification_provider
            for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert.id
            )
            if mapping.notification_provider.is_enabled
        ]

    @staticmethod
    def _failed_lately(alert: Alert, standing: ProviderStanding, now: datetime) -> bool:
        """Whether the provider's newest failed for good, reaching nobody, too lately
        for another to be sent for its own sake."""
        if standing.status != NotificationStatus.FAILED or standing.arrived:
            return False
        pause = FAILED_AGAIN_AFTER
        if alert.resend_interval_minutes is not None:
            pause = min(pause, timedelta(minutes=alert.resend_interval_minutes))
        return now < standing.decided_at + pause

    @staticmethod
    def _interval_passed(alert: Alert, told: Telling, now: datetime) -> bool:
        """Whether the alert has an interval and it passed since `told`."""
        if alert.resend_interval_minutes is None:
            return False
        interval = timedelta(minutes=alert.resend_interval_minutes)
        return now - (told.late_at(_LATE) or told.decided_at) >= interval

    @staticmethod
    async def _has_room(
        db: AsyncSession, provider: NotificationProvider, now: datetime
    ) -> bool:
        """Whether the provider's rate limit leaves room for one more, what it
        was sent within the window and all that awaits it counted, so that no
        more is queued than the window takes."""
        limit, minutes = provider.rate_limit_count, provider.rate_limit_window_minutes
        if not limit or not minutes:
            return True
        window = timedelta(minutes=min(minutes, _LONGEST_WINDOW_MINUTES))
        taken = await NotificationLogCRUD.count_reached_or_awaiting(
            db, provider.id, now - window
        )
        return taken < limit


class _Failures:
    """The failures in a row up to one result, for the check's own setting.

    Each agent of a check several run is counted on its own, as the alert's
    `consecutive_failures` counts them, so their number does not multiply the
    reminders.
    """

    def __init__(
        self,
        db: AsyncSession,
        alert: Alert,
        check: Check | None,
        result: CheckResult | None,
    ) -> None:
        self._db = db
        self._check = check
        self._result = result
        self._times = 0
        if (
            check is not None
            and result is not None
            and not result.success
            and alert.trigger_type in _FAILURE_TRIGGERS
        ):
            self._times = check.resend_notification_after or 0
        self._newest: list[CheckResult] | None = None

    async def enough_since(self, told: Telling) -> bool:
        """Whether the result's agent has failed as often as the check asks since
        `told`, this result the newest."""
        if not self._times or self._check is None or self._result is None:
            return False
        since = told.result_at or told.decided_at
        if (late_at := told.late_at(_LATE)) is not None:
            # Results are stamped by the agent's clock, which may run behind.
            behind = timedelta(seconds=self._result.agent.clock_behind_seconds or 0)
            since = max(since, late_at - behind)
        if self._result.timestamp <= since:
            return False
        if self._newest is None:
            self._newest = list(
                await AlertCRUD.get_recent_results_for_check(
                    self._db,
                    self._check.id,
                    self._times,
                    at_or_before=self._result.timestamp,
                    agent_id=self._result.agent_id,
                )
            )
        failed = [
            result
            for result in self._newest
            if not result.success and result.timestamp > since
        ]
        return len(failed) == self._times
