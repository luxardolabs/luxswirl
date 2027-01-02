"""
Notification delivery - the outbox side of alert notifications.

Alert evaluation decides a notification and writes it as a `pending` row of
`notification_logs` (`NotificationCoreService.queue_notifications`). The
delivery worker (`app/background/notification_delivery_worker.py`) drives this
service: it claims due rows in a short transaction (`claim_due`), delivers
each outside any transaction (`deliver`), then records the outcome in another
short transaction (`record`). No database lock is held while a provider is
waited on.
"""

from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import RECOVERY_NOT_ANNOUNCED, news_in
from app.core.telemetry import record_exception_in_span, set_span_attribute, spanned
from app.core.tracing import fail_span, following
from app.crud.alert_crud import AlertCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.models.alert_model import Alert
from app.models.enum_model import AlertNews, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.schemas.maintenance_cover_schema import Cover, maintenance_reason
from app.schemas.notification_delivery_schema import (
    ClaimedBatch,
    ClaimedDelivery,
    DeliveryOutcome,
)
from app.schemas.setting_schema import NetworkProtection
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_telling_core_service import AlertTellingCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService
from app.services.core.notification_core_service import (
    NotificationCoreService,
    kept_payload,
    notification_from_payload,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.notification_delivery")

# The longest one attempt may take, whatever timeout a provider's settings
# give it: past this the attempt counts as failed.
ATTEMPT_TIMEOUT_SECONDS = 120.0

# How long a claim holds a row. Longer than an attempt can take, so a row is
# claimed again only when its worker stopped (a crash, a restart) before
# recording the outcome; it is then delivered again.
CLAIM_LEASE = timedelta(seconds=ATTEMPT_TIMEOUT_SECONDS + 60)

# Attempts per notification, and the wait before each attempt after the first.
MAX_ATTEMPTS = 5
RETRY_DELAYS = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(minutes=30),
)

# How long a row a maintenance window holds waits before it is asked for again.
HELD_FOR = timedelta(seconds=30)


class NotificationDeliveryCoreService:
    """Claims, delivers and records queued alert notifications."""

    @staticmethod
    @spanned()
    async def claim_due(
        db: AsyncSession,
        now: datetime,
        limit: int,
        *,
        provider_share: int | None = None,
        idle_limit: int = 0,
        own_ids: Collection[UUID] = (),
    ) -> ClaimedBatch:
        """Claim up to `limit` due rows (`NotificationLogCRUD.claim_due`),
        taken in turn across providers, with at most `provider_share` (all of
        `limit`, by default) in flight for one provider across every server
        process, and beyond them the first due row of up to `idle_limit`
        providers with nothing in flight; never a row in `own_ids`.

        A row whose payload this release cannot read, or that cannot be
        judged or claimed, is failed, one that is no longer to be sent
        (`_refusal`) is recorded as suppressed, and one past its provider's
        rate limit as rate limited, here and now, each on its own; one a
        maintenance window holds is put off (`_put_off`); the rest
        are marked `sending` under a lease of `CLAIM_LEASE` and returned. The
        caller commits before delivering.
        """
        rows = await NotificationLogCRUD.claim_due(
            db,
            now,
            limit,
            provider_share=provider_share or max(limit, 1),
            idle_limit=idle_limit,
            own_ids=own_ids,
        )
        cover = await NotificationDeliveryCoreService._cover(db, rows, now)
        deliveries: list[ClaimedDelivery] = []
        ended = 0
        for row in rows:
            judged = await NotificationDeliveryCoreService._judge(db, row, now, cover)
            if isinstance(judged, ClaimedDelivery):
                deliveries.append(judged)
                continue
            if isinstance(judged, str):
                NotificationDeliveryCoreService._put_off(row, judged, now)
                await NotificationLogCRUD.save_logs(db)
                ended += 1
                continue
            status, reason = judged
            NotificationDeliveryCoreService._end(row, status, reason, now)
            await NotificationLogCRUD.save_logs(db)
            ended += 1
            logger.info(
                "Notification not delivered",
                extra={
                    "notification_log_id": str(row.id),
                    "status": status.value,
                    "reason": reason,
                },
            )
        network = await SettingsCoreService.get_network_protection(db)
        return ClaimedBatch(deliveries=deliveries, network=network, ended=ended)

    @staticmethod
    @spanned()
    async def _cover(
        db: AsyncSession, rows: Collection[NotificationLog], now: datetime
    ) -> Cover:
        """What the maintenance windows open now cover of what these rows tell of."""
        if not rows:
            return Cover()
        tellers = (MaintenanceHoldCoreService.found_by(row) for row in rows)
        return await MaintenanceCoverCoreService.cover(
            db,
            [now],
            {row.check_id for row in rows if row.check_id is not None},
            {
                agent_id
                for agent_id in (*tellers, *(row.agent_id for row in rows))
                if agent_id is not None
            },
        )

    @staticmethod
    def _put_off(row: NotificationLog, window_name: str, now: datetime) -> None:
        """Have a row wait while the window named holds it, asked for again soon: the
        window may be changed or ended at any time."""
        row.held_by = window_name
        row.error_message = maintenance_reason(window_name)
        if row.status == NotificationStatus.SENDING:
            row.status = NotificationStatus.RETRYING
        row.next_attempt_at = now + HELD_FOR
        row.lease_expires_at = None

    @staticmethod
    @spanned()
    async def _judge(
        db: AsyncSession, row: NotificationLog, now: datetime, cover: Cover
    ) -> ClaimedDelivery | tuple[NotificationStatus, str] | str:
        """A due row claimed for an attempt, the name of the maintenance window that
        holds it, or the status that ends it and why.

        A row whose settings break the judgement (a value no release should
        have stored) fails alone, and every other provider's rows are still
        claimed. The judgement writes last, so such a row has written nothing;
        a savepoint around each row would say the same at twice the time a
        claim takes. The database's own errors are nobody's row: they are
        raised, and the next pass finds every row as it was.
        """
        try:
            context = NotificationDeliveryCoreService._read(row)
            if not isinstance(context, NotificationContext):
                return context
            refusal = await NotificationDeliveryCoreService._refusal(
                db, row, now, cover
            )
            if refusal is not None:
                return refusal
            return await NotificationDeliveryCoreService._claim(db, row, context, now)
        except SQLAlchemyError as exc:
            record_exception_in_span(exc)
            raise
        # swallowed-exceptions: the failure is the row's outcome, recorded on it.
        except Exception as exc:
            record_exception_in_span(exc)
            logger.exception(
                "Queued notification cannot be prepared for delivery",
                extra={"notification_log_id": str(row.id)},
            )
            return NotificationStatus.FAILED, "Could not be prepared"

    @staticmethod
    @spanned()
    async def release(
        db: AsyncSession, claimed: list[ClaimedDelivery], now: datetime
    ) -> int:
        """Hand back the rows of attempts cut off by a graceful stop, due again
        at `now` (`NotificationLogCRUD.release_attempts`); a row another
        worker has claimed since stays that worker's."""
        return await NotificationLogCRUD.release_attempts(
            db, [(each.log_id, each.attempt) for each in claimed], now
        )

    @staticmethod
    def _read(
        row: NotificationLog,
    ) -> NotificationContext | tuple[NotificationStatus, str]:
        """The notification a row carries, or why it cannot be delivered: no
        payload, or one this release cannot read (written by another
        release, say), which fails that row alone."""
        if row.payload is None:
            return NotificationStatus.FAILED, "Nothing to deliver"
        try:
            return notification_from_payload(row.payload)
        except ValidationError:
            logger.warning(
                "Queued notification payload cannot be read",
                extra={"notification_log_id": str(row.id)},
            )
            return NotificationStatus.FAILED, "Unreadable payload"

    @staticmethod
    @spanned()
    async def _claim(
        db: AsyncSession,
        row: NotificationLog,
        context: NotificationContext,
        now: datetime,
    ) -> ClaimedDelivery | tuple[NotificationStatus, str]:
        """Mark a row `sending` for one more attempt, under a lease; failed
        when its provider's type is one this release does not know."""
        provider = row.notification_provider
        if provider.provider_type is None:
            return NotificationStatus.FAILED, "Unknown notification provider type"
        provider_config = dict(provider.config)
        attempt = await NotificationLogCRUD.mark_sending(
            db, row.id, lease_expires_at=now + CLAIM_LEASE
        )
        return ClaimedDelivery(
            log_id=row.id,
            attempt=attempt,
            provider_id=provider.id,
            provider_type=provider.provider_type,
            provider_config=provider_config,
            context=NotificationDeliveryCoreService._with_news(row, context),
            traceparent=row.traceparent,
        )

    @staticmethod
    def _with_news(
        row: NotificationLog, context: NotificationContext
    ) -> NotificationContext:
        """The notification with its news as this release words it: another
        release's row says it by its state alone, or in a word of its own."""
        news = AlertNews.known(context.news) or news_in(
            row.notification_hash, success=context.success
        )
        return replace(context, news=news)

    @staticmethod
    @spanned()
    async def _refusal(
        db: AsyncSession, row: NotificationLog, now: datetime, cover: Cover
    ) -> tuple[NotificationStatus, str] | str | None:
        """Why this row is not to be delivered now, or None to deliver it; the name of
        a maintenance window that holds it.

        Read as the alert stands at delivery: a notification whose alert,
        provider or check was disabled, deleted, taken off the alert or
        snoozed since it was decided is suppressed, and so is the recovery of
        an outage that reached nobody, and one a maintenance window held until
        what it tells of was over.
        """
        alert = row.alert
        if alert.is_deleted or not alert.is_enabled:
            return NotificationStatus.SUPPRESSED, "Alert is disabled"
        provider = row.notification_provider
        if provider.is_deleted:
            return NotificationStatus.SUPPRESSED, "Notification provider is deleted"
        if not provider.is_enabled:
            # Intentionally disabled — distinct from a delivery failure.
            return NotificationStatus.SUPPRESSED, "Notification provider is disabled"
        if not await AlertCRUD.provider_enabled_on_alert(db, alert.id, provider.id):
            return (
                NotificationStatus.SUPPRESSED,
                "Notification provider is not on the alert",
            )
        if row.check_id is not None:
            check_refusal = await NotificationDeliveryCoreService._check_refusal(
                db, alert, row.check_id, now
            )
            if check_refusal is not None:
                return NotificationStatus.SUPPRESSED, check_refusal
        if row.platform_problem_id is not None:
            problem = await PlatformProblemCRUD.get(db, row.platform_problem_id)
            if problem and problem.snoozed_until and problem.snoozed_until > now:
                return NotificationStatus.SUPPRESSED, "The problem is snoozed"
        held_by = await MaintenanceHoldCoreService.holding_row(db, row, cover, now)
        if held_by is not None:
            return held_by
        if row.held_by is not None and await MaintenanceHoldCoreService.over(db, row):
            return NotificationStatus.SUPPRESSED, maintenance_reason(row.held_by)
        if (row.payload or {}).get("is_recovery") and (
            await AlertTellingCoreService.ends_untold_outage(db, row)
        ):
            return NotificationStatus.SUPPRESSED, RECOVERY_NOT_ANNOUNCED
        limited, reason = await NotificationCoreService.check_rate_limit(
            db, provider, now=now, log_id=row.id
        )
        if limited:
            return NotificationStatus.RATE_LIMITED, reason or "Rate limit exceeded"
        return None

    @staticmethod
    @spanned(ids=("check_id",))
    async def _check_refusal(
        db: AsyncSession, alert: Alert, check_id: UUID, now: datetime
    ) -> str | None:
        """Why a notification about this check is not to be sent for this
        alert now: the check deleted, no longer covered by the alert (off it,
        switched off, or out of its filters), or the pair snoozed. None to
        send it."""
        if not await CheckCRUD.exists(db, check_id):
            return "Check is deleted"
        if not await AlertCoverageCoreService.covers(db, alert, check_id):
            return "Check is not on the alert"
        mapping = await AlertCRUD.get_check_mapping(db, alert.id, check_id)
        if mapping and mapping.snoozed_until and mapping.snoozed_until > now:
            return "Alert is snoozed for the check"
        return None

    @staticmethod
    def _end(
        row: NotificationLog,
        status: NotificationStatus,
        error: str | None,
        now: datetime,
    ) -> None:
        """Close a claimed row's delivery with `status`, keeping what it was to say
        (`kept_payload`), if this release can read it."""
        row.status = status
        row.error_message = error
        row.delivered_at = now
        unsent = NotificationDeliveryCoreService._read(row)
        row.payload = (
            kept_payload(unsent) if isinstance(unsent, NotificationContext) else None
        )
        row.next_attempt_at = None
        row.lease_expires_at = None

    @staticmethod
    @spanned()
    async def deliver(
        claimed: ClaimedDelivery, network: NetworkProtection
    ) -> DeliveryOutcome:
        """One attempt at a claimed row, with no database work: a span of the trace it
        was decided in, however much later. Where it is sent is the operator's own
        business, and no trace names the host."""
        async with following(
            claimed.traceparent,
            "NotificationDeliveryCoreService",
            "deliver",
            **{
                "notification.id": claimed.log_id,
                "notification.provider_type": claimed.provider_type,
                "notification.attempt": claimed.attempt,
            },
        ) as span:
            outcome = await NotificationCoreService.deliver(
                claimed.provider_type,
                claimed.provider_id,
                claimed.provider_config,
                replace(claimed.context, notification_id=claimed.log_id),
                network,
                timeout_seconds=ATTEMPT_TIMEOUT_SECONDS,
            )
            set_span_attribute("notification.status", outcome.status)
            set_span_attribute("notification.reached", outcome.received)
            if outcome.status != NotificationStatus.SENT:
                fail_span(span, "NotificationNotDelivered")
            return outcome

    @staticmethod
    @spanned()
    async def record(
        db: AsyncSession,
        claimed: ClaimedDelivery,
        outcome: DeliveryOutcome,
        now: datetime,
    ) -> bool:
        """Record an attempt's outcome.

        Sent, or failed for good (a refusal that would repeat, or the last of
        `MAX_ATTEMPTS`), ends the row's delivery; any other failure leaves it
        `retrying`, due again after the next of `RETRY_DELAYS`, its error
        shown meanwhile. An attempt somebody received, or may have, marks the
        row `reached`, which no later attempt takes back. False when the row is
        no longer this attempt's (see `NotificationLogCRUD.finish_attempt`).
        """
        done: dict[str, Any] = {
            "delivered_at": now,
            "payload": kept_payload(claimed.context),
            "next_attempt_at": None,
            "lease_expires_at": None,
        }
        if outcome.status == NotificationStatus.SENT:
            values = {**done, "status": NotificationStatus.SENT, "error_message": None}
        elif outcome.retryable and claimed.attempt < MAX_ATTEMPTS:
            delay = RETRY_DELAYS[min(claimed.attempt, len(RETRY_DELAYS)) - 1]
            values = {
                "status": NotificationStatus.RETRYING,
                "error_message": outcome.error,
                "next_attempt_at": now + delay,
                "lease_expires_at": None,
            }
        else:
            values = {
                **done,
                "status": NotificationStatus.FAILED,
                "error_message": outcome.error,
            }
        if outcome.received:
            values["reached"] = True
        recorded = await NotificationLogCRUD.finish_attempt(
            db, claimed.log_id, claimed.attempt, values
        )
        if not recorded:
            logger.warning(
                "Notification outcome not recorded: the row was deleted or claimed again",
                extra={
                    "notification_log_id": str(claimed.log_id),
                    "attempt": claimed.attempt,
                },
            )
        return recorded
