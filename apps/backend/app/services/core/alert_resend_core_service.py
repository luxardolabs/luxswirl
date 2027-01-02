"""
Alert resends - who is told, now, of an outage that goes on.

The rule, for each provider of the alert by itself, in one outage:

- First notice. It is owed the outage's first notice from the outage's start until one
  reaches it (`NotificationLog.reached`), whether or not the alert resends: a provider
  that was down, switched off or over its rate limit is told once it can be. Each is
  told the outage has ended with every other, once anybody was told.
- One put on the alert since. While the outage has reached nobody it is owed the first
  notice like the others. Else it is told when a reminder would next be due, counted
  from the newest that reached any provider, or sooner with what another is sent.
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
from app.core.telemetry import spanned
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
    @spanned()
    async def decide(
        db: AsyncSession,
        alert: Alert,
        last_notification: NotificationLog,
        check: Check | None = None,
        check_result: CheckResult | None = None,
        leave_out: UUID | None = None,
    ) -> SendDecision:
        """Same state as `last_notification`, the alert's newest for the subject: who is
        due its first notice or a reminder (see the module). `check` and its
        `check_result` are the check told of and the result judged, for an alert that
        goes by results. The provider `leave_out` is told nothing, and is no reason to
        tell another."""
        standings = await AlertTellingCoreService.standings(
            db, alert, last_notification
        )
        is_outage = AlertTellingCoreService.is_outage(alert, last_notification)
        now = utc_now()
        # What one put on the alert since counts from.
        newest_told = max(
            (standing.told for standing in standings.values() if standing.told),
            key=AlertResendCoreService._told_at,
            default=None,
        )
        by_count = _Failures(db, alert, check, check_result)
        due: dict[UUID, int] = {}
        # Told along with those due, if there are any.
        along: set[UUID] = set()
        providers = [
            provider
            for provider in await AlertResendCoreService._providers(db, alert)
            if provider.id != leave_out
        ]
        for provider in providers:
            standing = standings.get(provider.id)
            if standing is not None and standing.on_the_way:
                continue
            if standing and AlertResendCoreService._failed_lately(alert, standing, now):
                if standing.told is None and is_outage:
                    along.add(provider.id)
                continue
            times = standing.times_told if standing else 0
            since = standing.told if standing else newest_told
            if since is None:
                # Only an outage is owed: news of another state is not told late.
                is_due = is_outage
            else:
                is_due = (alert.max_resends is None or times <= alert.max_resends) and (
                    AlertResendCoreService._interval_passed(alert, since, now)
                    or await by_count.enough_since(since)
                )
            if is_due:
                due[provider.id] = times
            elif standing is None:
                along.add(provider.id)
        if not due:
            return _SILENT
        room = await AlertResendCoreService._with_room(
            db, [each for each in providers if each.id in due or each.id in along], now
        )
        told = {
            provider_id: due[provider_id] for provider_id in due if provider_id in room
        }
        if not told:
            return _SILENT
        told |= dict.fromkeys(along & room, 0)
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
    @spanned(ids=("alert_id",))
    async def with_room(
        db: AsyncSession, alert_id: UUID, decision: SendDecision
    ) -> SendDecision:
        """`decision` as it is recorded, by a pass that decides many before it records
        any: without the providers whose rate limit the ones recorded since took the
        room of. The next pass asks again. A new outage's goes to all."""
        if decision.told is None:
            return decision
        mappings = await AlertCRUD.list_active_notif_mappings_for_alert(db, alert_id)
        room = await AlertResendCoreService._with_room(
            db,
            [
                mapping.notification_provider
                for mapping in mappings
                if mapping.notification_provider.id in decision.told
            ],
            utc_now(),
        )
        told = {
            provider_id: times
            for provider_id, times in decision.told.items()
            if provider_id in room
        }
        return SendDecision(send=True, told=told) if told else _SILENT

    @staticmethod
    @spanned()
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
        return now - AlertResendCoreService._told_at(told) >= interval

    @staticmethod
    def _told_at(told: Telling) -> datetime:
        """When the provider was told: see the module."""
        return told.late_at(_LATE) or told.decided_at

    @staticmethod
    @spanned()
    async def _with_room(
        db: AsyncSession, providers: Collection[NotificationProvider], now: datetime
    ) -> set[UUID]:
        """Those of `providers` whose rate limit leaves room for one more, what each
        was sent within its window and all that awaits it counted, so that no
        more is queued than the window takes."""
        limits: dict[UUID, int] = {}
        since: dict[UUID, datetime] = {}
        for provider in providers:
            limit, minutes = (
                provider.rate_limit_count,
                provider.rate_limit_window_minutes,
            )
            if limit and minutes:
                limits[provider.id] = limit
                since[provider.id] = now - timedelta(
                    minutes=min(minutes, _LONGEST_WINDOW_MINUTES)
                )
        taken = await NotificationLogCRUD.count_reached_or_awaiting(db, since)
        return {
            provider.id
            for provider in providers
            if provider.id not in limits
            or taken.get(provider.id, 0) < limits[provider.id]
        }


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

    @spanned()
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
