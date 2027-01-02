"""
Summary report sends - makes the reports that are due or asked for, and gets each to the
mail server.

The scheduler runs `send_summary_reports` each minute. A report that is due is made, and
stored with the moment it was due as the report's next one is set, in one transaction:
so each is made once, a week the server was down for the hour included, and one that
cannot be made now is tried again at the next pass. Then every stored one that waits is
delivered as a notification is: the same provider, the same number of attempts and the
same waits between them, all under one Message-ID, with no transaction open. It goes
beside the notifications and not among them: no alert decided it, so nothing that asks
whether an alert was told may count it.
"""

import asyncio
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    NotFoundException,
    SummaryReportUnderWayException,
    ValidationException,
)
from app.core.long_reading import takes_a_turn
from app.core.report_schedule import hours_since, usual_hours
from app.core.telemetry import spanned
from app.crud.notification_provider_crud import NotificationProviderCRUD
from app.crud.summary_report_crud import SummaryReportCRUD
from app.db import worker_session
from app.models.enum_model import NotificationStatus
from app.models.notification_provider_model import NotificationProvider
from app.models.summary_report_model import SummaryReport, SummaryReportSend
from app.notifications.ready_mail import ReadyMail
from app.notifications.summary_report_mail import written
from app.schemas.notification_delivery_schema import DeliveryOutcome
from app.schemas.setting_schema import NetworkProtection
from app.schemas.summary_report_schema import (
    ClaimedReport,
    ReportContent,
    SummaryReportRead,
    SummaryReportSendResponse,
    SummaryReportText,
)
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.notification_delivery_core_service import (
    ATTEMPT_TIMEOUT_SECONDS,
    CLAIM_LEASE,
    MAX_ATTEMPTS,
    RETRY_DELAYS,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.summary_report_content_core_service import (
    SummaryReportContentCoreService,
)
from app.services.core.summary_report_core_service import (
    SummaryReportCoreService,
    provider_trouble,
    schedule_of,
    shown_send,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.summary_report_send")

# How many of each report are kept to read: half a year of a weekly one.
KEPT_SENDS = 26
# How many one claim takes, and are sent side by side.
_AT_ONCE = 10
# How long one pass goes on beginning reports: the next takes up the rest, well inside
# the limit of the job's run.
_MAKE_SECONDS = 600


class SummaryReportSendCoreService:
    """Previews, makes, sends and reads back summary reports."""

    # ── Asked for by a person ────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("report_id",))
    @takes_a_turn
    async def preview(db: AsyncSession, report_id: UUID) -> SummaryReportText:
        """What the report would say now. Nothing is stored or sent."""
        report = await SummaryReportCoreService.find(db, report_id)
        return written(
            await SummaryReportContentCoreService.make(
                db, report, utc_now(), usual_hours(report.frequency)
            )
        )

    @staticmethod
    @spanned(ids=("report_id",))
    @takes_a_turn
    async def send_now(
        db: AsyncSession, report_id: UUID, username: str
    ) -> SummaryReportSendResponse:
        """Make the report now, on or off, and have it sent within a minute. The one that
        is due comes all the same.

        Raises:
            SummaryReportNotFoundException: None has the id.
            SummaryReportUnderWayException: One asked for is still on its way.
            ValidationException: Its provider cannot send it.
        """
        report = await SummaryReportSendCoreService._require_free(db, report_id)
        provider = await SummaryReportSendCoreService._provider(db, report)
        if (trouble := provider_trouble(provider)) is not None:
            raise ValidationException(trouble)
        now = utc_now()
        content = await SummaryReportContentCoreService.make(
            db, report, now, usual_hours(report.frequency)
        )
        # Held only once it is made, which may take a while: of two asked for at once,
        # one is sent.
        await SummaryReportCoreService.find(db, report_id, lock=True)
        await SummaryReportSendCoreService._require_free(db, report_id)
        send = await SummaryReportSendCoreService._store(
            db, report_id, content, now, asked_by=username
        )
        logger.info(
            "Summary report asked for",
            extra={"report_id": str(report_id), "username": username},
        )
        return shown_send(send)

    @staticmethod
    @spanned(ids=("report_id",))
    async def last(db: AsyncSession, report_id: UUID) -> SummaryReportRead:
        """The last one made, by hand or when it was due: what it said and how it went.

        Raises:
            SummaryReportNotFoundException: None has the id.
            NotFoundException: None was made yet, or it cannot be read.
        """
        await SummaryReportCoreService.find(db, report_id)
        send = (await SummaryReportCRUD.last_sends(db, [report_id])).get(report_id)
        if send is None:
            raise NotFoundException(
                "This report was not made yet: preview it, or send it"
            )
        content = SummaryReportSendCoreService._content(send)
        if content is None:
            raise NotFoundException(
                "The last one was made by another release and cannot be read"
            )
        return SummaryReportRead(
            send=shown_send(send),
            report=written(content),
        )

    @staticmethod
    @spanned(ids=("report_id",))
    async def _require_free(db: AsyncSession, report_id: UUID) -> SummaryReport:
        report = await SummaryReportCoreService.find(db, report_id)
        if await SummaryReportCRUD.is_under_way(db, report_id):
            raise SummaryReportUnderWayException
        return report

    @staticmethod
    @spanned()
    async def _provider(
        db: AsyncSession, report: SummaryReport
    ) -> NotificationProvider | None:
        if report.notification_provider_id is None:
            return None
        return await NotificationProviderCRUD.get_by_id(
            db, report.notification_provider_id
        )

    @staticmethod
    def _content(send: SummaryReportSend) -> ReportContent | None:
        try:
            return ReportContent.model_validate(send.content)
        except ValidationError:
            logger.warning(
                "Stored summary report cannot be read", extra={"send_id": str(send.id)}
            )
            return None

    @staticmethod
    @spanned(ids=("report_id",))
    async def _store(
        db: AsyncSession,
        report_id: UUID,
        content: ReportContent,
        now: datetime,
        *,
        due_at: datetime | None = None,
        asked_by: str | None = None,
    ) -> SummaryReportSend:
        """Keep one made, to be sent, and drop the oldest."""
        send = await SummaryReportCRUD.add_send(
            db,
            SummaryReportSend(
                id=uuid4(),
                report_id=report_id,
                due_at=due_at,
                asked_by=asked_by,
                made_at=now,
                content=content.model_dump(mode="json"),
                status=NotificationStatus.PENDING,
                attempts=0,
                next_attempt_at=now,
            ),
        )
        await SummaryReportCRUD.keep_newest(db, report_id, KEPT_SENDS)
        return send

    # ── The scheduler's pass ─────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("report_id",))
    async def make_due(db: AsyncSession, report_id: UUID, now: datetime) -> bool:
        """Make the report that is due, unless it was changed, switched off or made
        meanwhile; whether it was."""
        report = await SummaryReportCRUD.get(db, report_id)
        if report is None or not report.is_enabled or report.next_due_at is None:
            return False
        due_at, changed_at = report.next_due_at, report.updated_at
        schedule = schedule_of(report)
        before = schedule.last_before(due_at)
        hours = (
            hours_since(before, now)
            if before is not None
            else usual_hours(report.frequency)
        )
        content = await SummaryReportContentCoreService.make(db, report, now, hours)
        held = await SummaryReportCRUD.get(db, report_id, lock=True)
        if held is None or (held.next_due_at, held.updated_at) != (due_at, changed_at):
            return False
        await SummaryReportSendCoreService._store(
            db, report_id, content, now, due_at=due_at
        )
        held.next_due_at = schedule.next_after(now)
        await SummaryReportCRUD.save(db, held)
        return True

    @staticmethod
    @spanned()
    async def claim(
        db: AsyncSession, now: datetime
    ) -> tuple[list[ClaimedReport], NetworkProtection, int]:
        """Take the ones to send now, each marked for one attempt under a lease; the
        settings its connection is held to; and how many more ended here, since they
        cannot be sent."""
        claimed, ended = [], 0
        for send in await SummaryReportCRUD.waiting(db, now, _AT_ONCE):
            # n-plus-one: ten a claim at the most
            report = await SummaryReportCoreService.find(db, send.report_id)
            provider = await SummaryReportSendCoreService._provider(db, report)
            content = SummaryReportSendCoreService._content(send)
            trouble = provider_trouble(provider)
            if send.due_at is not None and not report.is_enabled:
                send.status = NotificationStatus.SUPPRESSED
                send.error_message = "The report was switched off"
            elif provider is None or trouble is not None or content is None:
                send.status = NotificationStatus.FAILED
                send.error_message = trouble or "It cannot be read by this release"
            else:
                mail = written(content)
                send.status = NotificationStatus.SENDING
                send.attempts += 1
                send.lease_expires_at = now + CLAIM_LEASE
                claimed.append(
                    ClaimedReport(
                        send_id=send.id,
                        attempt=send.attempts,
                        provider_id=provider.id,
                        config=dict(provider.config),
                        mail=ReadyMail(send.id, mail.subject, mail.text, mail.html),
                    )
                )
                continue
            send.ended_at, send.next_attempt_at, send.lease_expires_at = now, None, None
            ended += 1
        await SummaryReportCRUD.flush(db)
        return claimed, await SettingsCoreService.get_network_protection(db), ended

    @staticmethod
    @spanned()
    async def deliver(
        claimed: ClaimedReport, network: NetworkProtection
    ) -> DeliveryOutcome:
        """One attempt, with no database work."""
        return await NotificationCoreService.deliver_mail(
            claimed.provider_id,
            claimed.config,
            claimed.mail,
            network,
            timeout_seconds=ATTEMPT_TIMEOUT_SECONDS,
        )

    @staticmethod
    @spanned()
    async def record(
        db: AsyncSession,
        claimed: ClaimedReport,
        outcome: DeliveryOutcome,
        now: datetime,
    ) -> None:
        """Record how an attempt ended, by the notifications' own number of attempts and
        waits between them."""
        values: dict[str, Any] = {
            "error_message": outcome.error,
            "lease_expires_at": None,
        }
        if outcome.retryable and claimed.attempt < MAX_ATTEMPTS:
            delay = RETRY_DELAYS[min(claimed.attempt, len(RETRY_DELAYS)) - 1]
            values |= {
                "status": NotificationStatus.RETRYING,
                "next_attempt_at": now + delay,
            }
        else:
            values |= {
                "status": outcome.status,
                "ended_at": now,
                "next_attempt_at": None,
            }
        await SummaryReportCRUD.finish_attempt(
            db, claimed.send_id, claimed.attempt, values
        )


async def _make_those_due(now: datetime) -> tuple[int, int]:
    """Make each report that is due, each in a transaction of its own; how many were
    made, and how many could not be."""
    async with worker_session() as db:
        due = [report.id for report in await SummaryReportCRUD.due(db, now)]
    made = failed = 0
    stop = time.monotonic() + _MAKE_SECONDS
    for report_id in due:
        if time.monotonic() >= stop:
            break
        try:
            async with worker_session() as db:
                made += await SummaryReportSendCoreService.make_due(
                    db, report_id, utc_now()
                )
        except Exception:
            # The others go out; this one stays due, and the Alerting page says so.
            logger.exception(
                "Summary report not made", extra={"report_id": str(report_id)}
            )
            failed += 1
    return made, failed


async def _send_those_waiting() -> tuple[int, int]:
    """Send each one that waits; how many went, and how many did not this time."""
    sent = failed = 0
    while True:
        async with worker_session() as db:
            claimed, network, ended = await SummaryReportSendCoreService.claim(
                db, utc_now()
            )
        failed += ended
        if not claimed:
            if not ended:
                return sent, failed
            continue
        outcomes: Sequence[DeliveryOutcome] = await asyncio.gather(
            *(SummaryReportSendCoreService.deliver(each, network) for each in claimed)
        )
        for each, outcome in zip(claimed, outcomes, strict=True):
            async with worker_session() as db:
                await SummaryReportSendCoreService.record(db, each, outcome, utc_now())
            sent += outcome.status == NotificationStatus.SENT
            failed += outcome.status != NotificationStatus.SENT


async def send_summary_reports() -> dict[str, Any]:
    """The scheduler job: make the reports that are due, and send those that wait. One
    that could not be made is an error of the job's; one the mail server refused is
    not, since the job did its part: the Alerting page says it."""
    made, not_made = await _make_those_due(utc_now())
    sent, not_sent = await _send_those_waiting()
    return {"made": made, "sent": sent, "not_sent": not_sent, "errors": not_made}
