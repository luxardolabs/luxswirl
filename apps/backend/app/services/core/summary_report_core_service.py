"""
Summary report core service - the reports as the admin API, MCP and the web serve them,
and what keeps one from arriving.

What a report says is `SummaryReportContentCoreService`'s, and making and sending one
`SummaryReportSendCoreService`'s.
"""

from collections.abc import Sequence
from datetime import datetime, time, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import report_words as words
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    SummaryReportNotFoundException,
    ValidationException,
    value_error_message,
)
from app.core.report_schedule import ReportSchedule
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.notification_provider_crud import NotificationProviderCRUD
from app.crud.status_page_crud import StatusPageCRUD
from app.crud.summary_report_crud import SummaryReportCRUD
from app.models.enum_model import (
    NotificationProviderType,
    NotificationStatus,
    ReportFrequency,
    ReportScope,
    Weekday,
)
from app.models.notification_provider_model import NotificationProvider
from app.models.summary_report_model import SummaryReport, SummaryReportSend
from app.schemas.summary_report_schema import (
    MAX_REPORTS,
    SummaryReportCreate,
    SummaryReportList,
    SummaryReportResponse,
    SummaryReportSendResponse,
    SummaryReportUpdate,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.summary_report")

# How long after it was due one that is not made is said to be late.
_LATE_AFTER = timedelta(minutes=15)


def schedule_of(report: SummaryReport) -> ReportSchedule:
    return ReportSchedule(
        frequency=report.frequency,
        send_time=time.fromisoformat(report.send_time),
        time_zone=report.time_zone,
        weekday=report.weekday,
        month_day=report.month_day,
    )


def shown_send(send: SummaryReportSend) -> SummaryReportSendResponse:
    return SummaryReportSendResponse(
        id=send.id,
        report_id=send.report_id,
        due_at=send.due_at,
        asked_by=send.asked_by,
        made_at=send.made_at,
        status=send.status,
        attempts=send.attempts,
        ended_at=send.ended_at,
        error=send.error_message,
    )


def provider_trouble(provider: NotificationProvider | None) -> str | None:
    """Why no report can go out through this provider now."""
    if provider is None or provider.is_deleted:
        return "Its email provider was deleted: choose another"
    if provider.provider_type != NotificationProviderType.EMAIL:
        return "Its provider sends no email: choose another"
    if not provider.is_enabled:
        return "Its email provider is switched off"
    return None


class SummaryReportCoreService:
    """List, read, make, change and delete summary reports."""

    # ── What keeps one from arriving ─────────────────────────────────────────

    @staticmethod
    def _trouble(
        report: SummaryReport,
        provider: NotificationProvider | None,
        last: SummaryReportSend | None,
        now: datetime,
    ) -> str | None:
        if (found := provider_trouble(provider)) is not None:
            return found
        if report.scope == ReportScope.STATUS_PAGE and report.status_page_id is None:
            return "Its status page was deleted, so it is about no check"
        if report.is_enabled and report.next_due_at is None:
            return "It is never due: this server does not know its time zone"
        if (
            report.is_enabled
            and report.next_due_at is not None
            and now - report.next_due_at > _LATE_AFTER
        ):
            due = words.moment(report.next_due_at, report.time_zone)
            return f"It was due {due}, and is not made yet"
        if last is None or last.error_message is None:
            return None
        if last.status == NotificationStatus.FAILED:
            return f"The last one was not sent: {last.error_message}"
        if last.status in (NotificationStatus.RETRYING, NotificationStatus.SENDING):
            return f"The last one is not sent yet, and is tried again: {last.error_message}"
        return None

    @staticmethod
    @spanned()
    async def _served(
        db: AsyncSession, reports: Sequence[SummaryReport]
    ) -> list[SummaryReportResponse]:
        now = utc_now()
        last = await SummaryReportCRUD.last_sends(db, [each.id for each in reports])
        providers = await NotificationProviderCRUD.get_by_ids(
            db,
            list(
                {
                    each.notification_provider_id
                    for each in reports
                    if each.notification_provider_id is not None
                }
            ),
        )
        served = []
        for report in reports:
            provider_id = report.notification_provider_id
            provider = providers.get(provider_id) if provider_id else None
            send = last.get(report.id)
            served.append(
                SummaryReportResponse(
                    id=report.id,
                    name=report.name,
                    is_enabled=report.is_enabled,
                    frequency=report.frequency,
                    weekday=report.weekday,
                    month_day=report.month_day,
                    send_time=report.send_time,
                    time_zone=report.time_zone,
                    scope=report.scope,
                    tags=list(report.tags),
                    status_page_id=report.status_page_id,
                    notification_provider_id=provider_id if provider else None,
                    next_due_at=report.next_due_at,
                    trouble=SummaryReportCoreService._trouble(
                        report, provider, send, now
                    ),
                    last_send=shown_send(send) if send is not None else None,
                    created_by=report.created_by,
                    created_at=report.created_at,
                    updated_at=report.updated_at,
                )
            )
        return served

    @staticmethod
    @spanned()
    async def troubles(db: AsyncSession) -> list[str]:
        """What keeps each report that is on from arriving, for the Alerting page."""
        reports = await SummaryReportCRUD.list_all(db)
        return [
            f"The report {report.name}: {report.trouble[0].lower()}{report.trouble[1:]}"
            for report in await SummaryReportCoreService._served(
                db, [each for each in reports if each.is_enabled]
            )
            if report.trouble is not None
        ]

    # ── Reads ────────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def list_reports(db: AsyncSession) -> SummaryReportList:
        """Every report, by name."""
        reports = await SummaryReportCRUD.list_all(db)
        return SummaryReportList(
            items=await SummaryReportCoreService._served(db, reports)
        )

    @staticmethod
    @spanned(ids=("report_id",))
    async def find(
        db: AsyncSession, report_id: UUID, *, lock: bool = False
    ) -> SummaryReport:
        """The report's row.

        Raises:
            SummaryReportNotFoundException: None has the id.
        """
        report = await SummaryReportCRUD.get(db, report_id, lock=lock)
        if report is None:
            raise SummaryReportNotFoundException(report_id)
        return report

    @staticmethod
    @spanned(ids=("report_id",))
    async def get_report(db: AsyncSession, report_id: UUID) -> SummaryReportResponse:
        report = await SummaryReportCoreService.find(db, report_id)
        return (await SummaryReportCoreService._served(db, [report]))[0]

    # ── Writes ───────────────────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("provider_id",))
    async def _require_named(
        db: AsyncSession, provider_id: UUID | None, page_id: UUID | None
    ) -> None:
        """The provider and the page a write names are there, and that one sends email."""
        if page_id is not None and await StatusPageCRUD.get_by_id(db, page_id) is None:
            raise ValidationException(f"No status page has the id {page_id}")
        if provider_id is None:
            return
        provider = await NotificationProviderCRUD.get_by_id(db, provider_id)
        if provider is None:
            raise ValidationException(
                f"No notification provider has the id {provider_id}"
            )
        if provider.provider_type != NotificationProviderType.EMAIL:
            raise ValidationException(
                f"{provider.friendly_name} sends no email: a report goes out through an "
                "email provider"
            )

    @staticmethod
    def _write(
        report: SummaryReport, data: SummaryReportCreate, scope: ReportScope
    ) -> None:
        """Give a report what `data` says, and the moment it is next due. One that is on
        and overdue stays so while its schedule is unchanged; one switched on waits for
        its next moment.

        Raises:
            ValidationException: The fields make no report.
        """
        try:
            data.require_whole()
        except ValueError as e:
            raise ValidationException(value_error_message(e)) from None
        before = schedule_of(report) if report.is_enabled else None
        weekly = data.frequency == ReportFrequency.WEEKLY
        report.name = data.name
        report.is_enabled = data.is_enabled
        report.frequency = data.frequency
        report.weekday = (data.weekday or Weekday.MONDAY) if weekly else None
        report.month_day = None if weekly else data.month_day or 1
        report.send_time = data.send_time
        report.time_zone = data.time_zone
        report.scope = scope
        report.tags = list(data.tags)
        report.status_page_id = data.status_page_id
        report.notification_provider_id = data.notification_provider_id
        schedule = schedule_of(report)
        if not report.is_enabled:
            report.next_due_at = None
        elif schedule != before or report.next_due_at is None:
            report.next_due_at = schedule.next_after(utc_now())

    @staticmethod
    @spanned()
    async def create_report(
        db: AsyncSession, data: SummaryReportCreate, username: str
    ) -> SummaryReportResponse:
        """Make a report. It goes out by itself only once it is on."""
        report = SummaryReport(id=uuid4(), created_by=username, is_enabled=False)
        SummaryReportCoreService._write(report, data, data.scope)
        await SummaryReportCoreService._require_named(
            db, data.notification_provider_id, data.status_page_id
        )
        await SummaryReportCRUD.hold_limit(db)
        if len(await SummaryReportCRUD.list_all(db)) >= MAX_REPORTS:
            raise ValidationException(f"There can be at most {MAX_REPORTS} reports")
        await SummaryReportCRUD.save(db, report)
        logger.info(
            "Summary report created",
            extra={"report_id": str(report.id), "username": username},
        )
        return await SummaryReportCoreService.get_report(db, report.id)

    @staticmethod
    @spanned(ids=("report_id",))
    async def update_report(
        db: AsyncSession, report_id: UUID, changes: SummaryReportUpdate, username: str
    ) -> SummaryReportResponse:
        """Change the fields sent.

        Raises:
            SummaryReportNotFoundException: None has the id.
            ValidationException: The report they leave is none, or names nothing.
        """
        report = await SummaryReportCoreService.find(db, report_id, lock=True)
        sent = changes.model_dump(exclude_unset=True)
        whole = {
            "name": report.name,
            "is_enabled": report.is_enabled,
            "frequency": report.frequency,
            "weekday": report.weekday,
            "month_day": report.month_day,
            "send_time": report.send_time,
            "time_zone": report.time_zone,
            "tags": list(report.tags),
            "status_page_id": report.status_page_id,
            "notification_provider_id": report.notification_provider_id,
            **sent,
        }
        if whole["frequency"] != report.frequency:
            # The day it had says nothing of the one it is given.
            whole |= {name: sent.get(name) for name in ("weekday", "month_day")}
        if whole["notification_provider_id"] is None:
            raise ValidationException(
                "Its email provider was deleted: send notification_provider_id too"
            )
        try:
            data = SummaryReportCreate(**whole)
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(value_error_message(e)) from None
        # One whose page was deleted is about no check until it is told which, never about
        # every check because its name was changed.
        asked = {"status_page_id", "tags"} & sent.keys()
        SummaryReportCoreService._write(
            report, data, data.scope if asked else report.scope
        )
        # What it named before may be gone, and is no reason not to switch it off.
        await SummaryReportCoreService._require_named(
            db, sent.get("notification_provider_id"), sent.get("status_page_id")
        )
        report.updated_at = utc_now()
        await SummaryReportCRUD.save(db, report)
        logger.info(
            "Summary report changed",
            extra={"report_id": str(report.id), "username": username},
        )
        return await SummaryReportCoreService.get_report(db, report.id)

    @staticmethod
    @spanned(ids=("report_id",))
    async def delete_report(db: AsyncSession, report_id: UUID, username: str) -> None:
        """Delete a report, with the ones made of it."""
        report = await SummaryReportCoreService.find(db, report_id, lock=True)
        await SummaryReportCRUD.delete(db, report)
        logger.info(
            "Summary report deleted",
            extra={"report_id": str(report_id), "username": username},
        )
