"""
Summary reports view service - the page that lists the reports, their form, and what one
says.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import report_words as words
from app.core.display_settings import current_display_settings
from app.core.exceptions import ValidationException, value_error_message
from app.core.maintenance_schedule import read_time_zone, time_zone_names
from app.core.telemetry import record_exception_in_span, spanned
from app.models.enum_model import (
    NotificationProviderType,
    NotificationStatus,
    ReportedState,
    ReportFrequency,
    ReportScope,
    UserRole,
    Weekday,
)
from app.schemas.auth_schema import AuthedUser
from app.schemas.summary_report_schema import (
    ReportContent,
    SummaryReportCreate,
    SummaryReportResponse,
    SummaryReportSendResponse,
    SummaryReportUpdate,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from app.services.core.summary_report_core_service import SummaryReportCoreService
from app.services.core.summary_report_send_core_service import (
    SummaryReportSendCoreService,
)

# More than any install has: a form offers them all.
_CHOICES_READ = 1_000

_SEND_WORDS = {
    NotificationStatus.PENDING: "goes out within a minute",
    NotificationStatus.SENDING: "is being sent",
    NotificationStatus.RETRYING: "not sent yet, and tried again",
    NotificationStatus.SENT: "sent",
    NotificationStatus.FAILED: "not sent",
    NotificationStatus.SUPPRESSED: "not sent",
}
# What each is drawn as (macros/states.html); the report's own words say which it is.
_STATE_SHAPES = {
    ReportedState.DOWN: "down",
    ReportedState.NEVER: "unknown",
    ReportedState.SILENT: "unknown",
    ReportedState.DEGRADED: "degraded",
    ReportedState.LATE: "late",
    ReportedState.WAITING: "unknown",
    ReportedState.UP: "up",
    ReportedState.DISABLED: "paused",
}


class SummaryReportsViewService:
    """Context and form handling for summary reports."""

    # ── The page ─────────────────────────────────────────────────────────────

    @staticmethod
    def _when(report: SummaryReportResponse) -> str:
        """When it goes out, in words."""
        if report.frequency == ReportFrequency.WEEKLY and report.weekday is not None:
            day = f"Every {report.weekday.value.capitalize()}"
        elif (report.month_day or 1) > 28:
            day = f"Every month on day {report.month_day}, or its last"
        else:
            day = f"Every month on day {report.month_day}"
        return f"{day} at {report.send_time} ({report.time_zone})"

    @staticmethod
    def _about(report: SummaryReportResponse, pages: dict[UUID, str]) -> str:
        match report.scope:
            case ReportScope.STATUS_PAGE:
                page = (
                    pages.get(report.status_page_id) if report.status_page_id else None
                )
                return (
                    f"Status page {page}" if page else "A status page that was deleted"
                )
            case ReportScope.TAGS:
                return "Checks tagged"
            case ReportScope.ALL:
                return "Every check"

    @staticmethod
    def _went(send: SummaryReportSendResponse | None) -> str | None:
        return _SEND_WORDS.get(send.status, send.status) if send is not None else None

    @staticmethod
    @spanned()
    async def _pages(db: AsyncSession) -> dict[UUID, str]:
        pages, _ = await StatusPageCoreService.list_status_pages(
            db, limit=_CHOICES_READ
        )
        return {page.id: page.name for page in pages}

    @staticmethod
    @spanned()
    async def _mail_providers(db: AsyncSession) -> dict[UUID, str]:
        providers, _ = await NotificationCoreService.list_providers(
            db, limit=_CHOICES_READ, provider_type=NotificationProviderType.EMAIL
        )
        return {
            provider.id: provider.friendly_name
            + ("" if provider.is_enabled else " (off)")
            for provider in providers
        }

    @staticmethod
    @spanned()
    async def build_list_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The page: every report, by name."""
        listed = await SummaryReportCoreService.list_reports(db)
        pages = await SummaryReportsViewService._pages(db)
        providers = await SummaryReportsViewService._mail_providers(db)

        def u(name: str, report: SummaryReportResponse) -> str:
            return str(request.url_for(name, report_id=report.id).path)

        return {
            "current_user": current_user,
            "page_title": "Reports",
            "reports": [
                {
                    "id": report.id,
                    "name": report.name,
                    "is_enabled": report.is_enabled,
                    "when": SummaryReportsViewService._when(report),
                    "next_due_at": report.next_due_at,
                    "about": SummaryReportsViewService._about(report, pages),
                    "tags": report.tags,
                    "provider": (
                        providers.get(report.notification_provider_id)
                        if report.notification_provider_id
                        else None
                    ),
                    "trouble": report.trouble,
                    "last_made_at": (
                        report.last_send.made_at if report.last_send else None
                    ),
                    "last_went": SummaryReportsViewService._went(report.last_send),
                    "urls": {
                        "preview": u("summary_reports.preview", report),
                        "last": u("summary_reports.last", report),
                        "send": u("summary_reports.send", report),
                        "edit_form": u("summary_reports.edit", report),
                        "delete": u("summary_reports.delete", report),
                    },
                }
                for report in listed.items
            ],
            "has_mail_provider": bool(providers),
            "is_admin": current_user.role == UserRole.ADMIN,
            "columns": [
                {"label": "Report"},
                {"label": "When"},
                {"label": "About"},
                {"label": "The last one"},
                {"label": "Actions", "align": "right"},
            ],
            "create_form_url": request.url_for("summary_reports.new").path,
        }

    # ── What one says ────────────────────────────────────────────────────────

    @staticmethod
    def _said(content: ReportContent) -> dict[str, Any]:
        """A report as the panel draws it, in the words of its mail."""
        zone = content.time_zone
        return {
            "name": content.name,
            "headline": content.headline,
            "about": content.about,
            "time_zone": zone,
            "since": words.moment(content.since, zone),
            "made_at": words.moment(content.made_at, zone),
            "total": content.total,
            "needs_a_look": content.needs_a_look,
            "states": words.state_line(content),
            "overall": words.did(content.overall),
            "overall_before": (
                words.did(content.overall_before) if content.overall_before else None
            ),
            "checks": [
                {
                    "name": check.name,
                    "state": words.STATE_WORDS[check.state],
                    "shape": _STATE_SHAPES[check.state],
                    "period": words.did(check.period),
                    "before": words.did(check.before) if check.before else None,
                }
                for check in content.checks
            ],
            "left_out": words.left_out(content),
            "not_known": words.not_known(content),
        }

    @staticmethod
    @spanned(ids=("report_id",))
    async def build_preview_context(
        db: AsyncSession, current_user: AuthedUser, report_id: UUID
    ) -> dict[str, Any]:
        """What it would say now (raises SummaryReportNotFoundException)."""
        report = await SummaryReportSendCoreService.preview(db, report_id)
        return {
            "current_user": current_user,
            "title": "Preview",
            "subject": report.subject,
            "went": "Nothing was sent",
            "error": None,
            "report": SummaryReportsViewService._said(report.content),
        }

    @staticmethod
    @spanned(ids=("report_id",))
    async def build_last_context(
        db: AsyncSession, current_user: AuthedUser, report_id: UUID
    ) -> dict[str, Any]:
        """The last one made (raises NotFoundException when there is none)."""
        last = await SummaryReportSendCoreService.last(db, report_id)
        asked = f", asked for by {last.send.asked_by}" if last.send.asked_by else ""
        went = SummaryReportsViewService._went(last.send) or ""
        return {
            "current_user": current_user,
            "title": "The last report",
            "subject": last.report.subject,
            "went": f"{went[:1].upper()}{went[1:]}{asked}",
            "error": last.send.error,
            "report": SummaryReportsViewService._said(last.report.content),
        }

    # ── The form ─────────────────────────────────────────────────────────────

    @staticmethod
    def _options(names: dict[UUID, str]) -> list[dict[str, Any]]:
        """What a select offers, by name."""
        by_name = sorted(names.items(), key=lambda named: named[1].lower())
        return [{"value": value, "label": name} for value, name in by_name]

    @staticmethod
    @spanned()
    async def _choices(db: AsyncSession, tags: list[str]) -> dict[str, Any]:
        in_use = {*tags, *await CheckCoreService.get_all_tags_combined(db)}
        return {
            "tags": sorted(in_use),
            "pages": SummaryReportsViewService._options(
                await SummaryReportsViewService._pages(db)
            ),
            "providers": SummaryReportsViewService._options(
                await SummaryReportsViewService._mail_providers(db)
            ),
            "weekdays": [
                {"value": day.value, "label": day.value.capitalize()} for day in Weekday
            ],
            "time_zones": time_zone_names(),
        }

    @staticmethod
    @spanned()
    async def build_new_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The empty form: every check, each Monday morning, switched off."""
        return {
            "current_user": current_user,
            "choices": await SummaryReportsViewService._choices(db, []),
            "form": {
                "action": request.url_for("summary_reports.create").path,
                "is_edit": False,
                "name": "",
                "is_enabled": False,
                "frequency": ReportFrequency.WEEKLY,
                "weekday": Weekday.MONDAY,
                "month_day": 1,
                "send_time": "08:00",
                "time_zone": current_display_settings().timezone,
                "scope": ReportScope.ALL,
                "tags": [],
                "status_page_id": None,
                "notification_provider_id": None,
            },
        }

    @staticmethod
    @spanned(ids=("report_id",))
    async def build_edit_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, report_id: UUID
    ) -> dict[str, Any]:
        """The form of one report (raises SummaryReportNotFoundException)."""
        report = await SummaryReportCoreService.get_report(db, report_id)
        return {
            "current_user": current_user,
            "choices": await SummaryReportsViewService._choices(db, report.tags),
            "form": {
                "action": request.url_for(
                    "summary_reports.update", report_id=report_id
                ).path,
                "is_edit": True,
                "name": report.name,
                "is_enabled": report.is_enabled,
                "frequency": report.frequency,
                "weekday": report.weekday or Weekday.MONDAY,
                "month_day": report.month_day or 1,
                "send_time": report.send_time,
                "time_zone": report.time_zone,
                "scope": report.scope,
                "tags": report.tags,
                "status_page_id": report.status_page_id,
                "notification_provider_id": report.notification_provider_id,
            },
        }

    @staticmethod
    def _sent(form: dict[str, Any]) -> dict[str, Any]:
        """The posted form as the fields of a report.

        Raises:
            ValueError: What a person has yet to choose.
        """
        zone = form["time_zone"].strip()
        try:
            read_time_zone(zone)
        except ValueError as e:
            raise ValueError(f"The time zone {e}") from None
        if form["notification_provider_id"] is None:
            raise ValueError("Choose the email provider it goes out through")
        weekly = form["frequency"] == ReportFrequency.WEEKLY
        tags = (form["tags"] or []) if form["scope"] == ReportScope.TAGS else []
        page = (
            form["status_page_id"] if form["scope"] == ReportScope.STATUS_PAGE else None
        )
        if form["scope"] == ReportScope.TAGS and not tags:
            raise ValueError("Tick the tags it is about")
        if form["scope"] == ReportScope.STATUS_PAGE and page is None:
            raise ValueError("Choose the status page it is about")
        return {
            "name": form["name"],
            "is_enabled": form["is_enabled"],
            "frequency": form["frequency"],
            "weekday": form["weekday"] if weekly else None,
            "month_day": None if weekly else form["month_day"],
            "send_time": form["send_time"][:5],
            "time_zone": zone,
            "tags": tags,
            "status_page_id": page,
            "notification_provider_id": form["notification_provider_id"],
        }

    @staticmethod
    def _saved(report: SummaryReportResponse) -> str:
        if report.next_due_at is None:
            return "Report saved. It is off: preview it, then switch it on"
        due = words.moment(report.next_due_at, report.time_zone)
        return f"Report saved. It goes out next on {due}"

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession, current_user: AuthedUser, form: dict[str, Any]
    ) -> str:
        """Make the report; what to say of it.

        Raises:
            ValidationException: A field is not what a report takes.
        """
        try:
            data = SummaryReportCreate(**SummaryReportsViewService._sent(form))
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(value_error_message(e)) from None
        return SummaryReportsViewService._saved(
            await SummaryReportCoreService.create_report(
                db, data, current_user.username
            )
        )

    @staticmethod
    @spanned(ids=("report_id",))
    async def update(
        db: AsyncSession,
        current_user: AuthedUser,
        report_id: UUID,
        form: dict[str, Any],
    ) -> str:
        """Save the form; what to say of the report.

        Raises:
            ValidationException: A field is not what a report takes.
        """
        try:
            changes = SummaryReportUpdate(**SummaryReportsViewService._sent(form))
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(value_error_message(e)) from None
        return SummaryReportsViewService._saved(
            await SummaryReportCoreService.update_report(
                db, report_id, changes, current_user.username
            )
        )

    @staticmethod
    @spanned(ids=("report_id",))
    async def send(db: AsyncSession, current_user: AuthedUser, report_id: UUID) -> None:
        await SummaryReportSendCoreService.send_now(
            db, report_id, current_user.username
        )

    @staticmethod
    @spanned(ids=("report_id",))
    async def delete(
        db: AsyncSession, current_user: AuthedUser, report_id: UUID
    ) -> None:
        await SummaryReportCoreService.delete_report(
            db, report_id, current_user.username
        )
