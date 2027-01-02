"""
Maintenance windows view service - the page that lists the windows, and their form.
"""

from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.display_settings import current_display_settings
from app.core.exceptions import ValidationException, value_error_message
from app.core.maintenance_schedule import read_time_zone, time_zone_names
from app.core.telemetry import record_exception_in_span, spanned
from app.models.enum_model import (
    MaintenanceWindowKind,
    MaintenanceWindowState,
    UserRole,
    Weekday,
)
from app.schemas.auth_schema import AuthedUser
from app.schemas.maintenance_window_schema import (
    MaintenanceWindowCreate,
    MaintenanceWindowResponse,
    MaintenanceWindowUpdate,
)
from app.schemas.pagination_schema import build_pagination
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.core.settings_core_service import SettingsCoreService

# A length of time is typed in hours when it is whole in them.
_UNITS = {"hours": 60, "minutes": 1}

_BADGES = {
    MaintenanceWindowState.OPEN: ("Open now", "purple"),
    MaintenanceWindowState.UPCOMING: ("Planned", "info"),
    MaintenanceWindowState.OVER: ("Over", "neutral"),
}


def _length(minutes: int) -> tuple[int, str]:
    unit = "hours" if minutes % 60 == 0 else "minutes"
    return minutes // _UNITS[unit], unit


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


class MaintenanceWindowsViewService:
    """Context and form handling for maintenance windows."""

    # ── The page ─────────────────────────────────────────────────────────────

    @staticmethod
    def _repeats(window: MaintenanceWindowResponse) -> str:
        """When a weekly window opens, in words."""
        days = (
            "Every day"
            if len(window.days) == len(Weekday)
            else ", ".join(day.value.capitalize() for day in window.days)
        )
        number, unit = _length(window.duration_minutes or 0)
        return (
            f"{days} at {window.start_time} ({window.time_zone}), "
            f"for {_count(number, unit.removesuffix('s'))}"
        )

    @staticmethod
    def _covers(window: MaintenanceWindowResponse) -> str:
        """How much it covers now, in words."""
        covered = window.covers_now
        parts = [_count(covered.checks, "check")]
        if covered.checks_in_part:
            parts.append(f"{covered.checks_in_part} on some of their agents")
        if covered.agents:
            parts.append(_count(covered.agents, "agent"))
        return ", ".join(parts)

    @staticmethod
    def _row(request: Request, window: MaintenanceWindowResponse) -> dict[str, Any]:
        def u(name: str) -> str:
            return str(request.url_for(name, window_id=window.id).path)

        label, variant = _BADGES[window.state]
        return {
            "id": window.id,
            "name": window.name,
            "badge": label,
            "badge_variant": variant,
            "is_open": window.state == MaintenanceWindowState.OPEN,
            "opens_at": window.opens_at or window.starts_at,
            "closes_at": window.closes_at or window.ends_at,
            "repeats": (
                MaintenanceWindowsViewService._repeats(window)
                if window.kind == MaintenanceWindowKind.WEEKLY
                else None
            ),
            "covers": MaintenanceWindowsViewService._covers(window),
            "covers_nothing": not (
                window.covers_now.checks
                or window.covers_now.checks_in_part
                or window.covers_now.agents
            ),
            "tags": window.tags,
            "with_dependents": window.include_dependents,
            "public_text": window.public_text if window.show_on_status_pages else None,
            "urls": {
                "edit_form": u("maintenance_windows.edit"),
                "end": u("maintenance_windows.end"),
                "delete": u("maintenance_windows.delete"),
            },
        }

    @staticmethod
    @spanned()
    async def build_list_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        *,
        page: int,
        per_page: int | None,
        state: MaintenanceWindowState | None,
    ) -> dict[str, Any]:
        """The page: what is open, what comes next, then what is over."""
        if per_page is None:
            per_page = await SettingsCoreService.get_setting(
                db, "general.default_page_size", 50
            )
        listed = await MaintenanceWindowCoreService.list_windows(
            db, page=page, per_page=per_page, state=state
        )
        return {
            "current_user": current_user,
            "page_title": "Maintenance",
            "windows": [
                MaintenanceWindowsViewService._row(request, window)
                for window in listed.items
            ],
            "state": state,
            "states": [(each.value, _BADGES[each][0]) for each in _BADGES],
            "columns": [
                {"label": "Window"},
                {"label": "When"},
                {"label": "Covers now"},
                (
                    {"label": "Status pages say"}
                    if current_user.role == UserRole.VIEWER
                    else {"label": "Actions", "align": "right"}
                ),
            ],
            "pagination": build_pagination(
                page=page,
                per_page=per_page,
                total=listed.total,
                filters={"state": state.value if state else None},
            ),
            "list_url": request.url_for("maintenance_windows.index").path,
            "create_form_url": request.url_for("maintenance_windows.new").path,
        }

    # ── The form ─────────────────────────────────────────────────────────────

    @staticmethod
    def _shown(at: datetime | None, zone: str) -> str:
        """A moment as the form shows it, in the window's time zone."""
        if at is None:
            return ""
        try:
            known = read_time_zone(zone)
        except ValueError:
            known = read_time_zone("UTC")
        local = at.astimezone(known).replace(tzinfo=None)
        return local.isoformat(timespec="minutes")

    @staticmethod
    def _typed(text: str, zone: str, field: str) -> datetime | None:
        """A moment typed in the form, read in the time zone it names."""
        if not text.strip():
            return None
        try:
            return datetime.fromisoformat(text.strip()).replace(
                tzinfo=read_time_zone(zone)
            )
        except ValueError:
            raise ValueError(f"{field} is not a date and a time") from None

    @staticmethod
    @spanned()
    async def _choices(
        db: AsyncSession,
        tags: Iterable[str],
        agents: Collection[UUID],
        checks: Collection[UUID],
    ) -> dict[str, Any]:
        """What a window may cover: the tags in use, each agent that may run a check
        and each enabled check, with the window's own of each whatever became of it."""
        enabled = await CheckApiCoreService.list_all_check_views(db)
        listed = {check.id for check in enabled}
        named = await CheckCoreService.get_checks_by_ids(
            db, [check_id for check_id in checks if check_id not in listed]
        )
        known = await AgentCoreService.get_admitted_agents(db)
        offered = {agent.id: agent.agent_name or agent.hostname for agent in known}
        in_use = {*tags, *await CheckCoreService.get_all_tags_combined(db)}
        return {
            "tags": [(tag, tag) for tag in sorted(in_use)],
            "agents": [
                *offered.items(),
                *(
                    (agent_id, "An agent that is archived or held out")
                    for agent_id in agents
                    if agent_id not in offered
                ),
            ],
            "checks": [
                *((check.id, f"{check.display_name} (disabled)") for check in named),
                *((check.id, check.display_name) for check in enabled),
            ],
            "days": [day.value for day in Weekday],
            "time_zones": time_zone_names(),
            "units": list(_UNITS),
        }

    @staticmethod
    @spanned()
    async def build_new_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The empty form: once, for four hours from now, in the display time zone."""
        zone = current_display_settings().timezone
        now = utc_now()
        return {
            "current_user": current_user,
            "choices": await MaintenanceWindowsViewService._choices(db, (), (), ()),
            "form": {
                "action": request.url_for("maintenance_windows.create").path,
                "is_edit": False,
                "name": "",
                "kind": MaintenanceWindowKind.ONCE,
                "starts_at": MaintenanceWindowsViewService._shown(now, zone),
                "ends_at": MaintenanceWindowsViewService._shown(
                    now + timedelta(hours=4), zone
                ),
                "days": [],
                "start_time": "22:00",
                "duration": 4,
                "duration_unit": "hours",
                "time_zone": zone,
                "tags": [],
                "agent_ids": [],
                "check_ids": [],
                "include_dependents": False,
                "show_on_status_pages": False,
                "public_text": "",
            },
        }

    @staticmethod
    @spanned(ids=("window_id",))
    async def build_edit_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, window_id: UUID
    ) -> dict[str, Any]:
        """The form of one window (raises MaintenanceWindowNotFoundException)."""
        window = await MaintenanceWindowCoreService.get_window(db, window_id)
        zone = window.time_zone
        shown = MaintenanceWindowsViewService._shown
        duration, unit = _length(window.duration_minutes or 240)
        return {
            "current_user": current_user,
            "choices": await MaintenanceWindowsViewService._choices(
                db, window.tags, window.agent_ids, window.check_ids
            ),
            "form": {
                "action": request.url_for(
                    "maintenance_windows.update", window_id=window_id
                ).path,
                "is_edit": True,
                "version": window.updated_at.isoformat(),
                "name": window.name,
                "kind": window.kind,
                "starts_at": shown(window.starts_at, zone),
                "ends_at": shown(window.ends_at, zone),
                "days": window.days,
                "start_time": window.start_time or "22:00",
                "duration": duration,
                "duration_unit": unit,
                "time_zone": zone,
                "tags": window.tags,
                "agent_ids": window.agent_ids,
                "check_ids": window.check_ids,
                "include_dependents": window.include_dependents,
                "show_on_status_pages": window.show_on_status_pages,
                "public_text": window.public_text,
            },
        }

    @staticmethod
    @spanned()
    async def _sent(db: AsyncSession, form: dict[str, Any]) -> dict[str, Any]:
        """The posted form as the fields of a window, but for a check or agent deleted
        since it was opened."""
        check_ids, agent_ids = await MaintenanceWindowCoreService.still_there(
            db, form["check_ids"] or [], form["agent_ids"] or []
        )
        zone = form["time_zone"].strip()
        try:
            read_time_zone(zone)
        except ValueError as e:
            record_exception_in_span(e)
            raise ValueError(f"The time zone {e}") from None
        sent: dict[str, Any] = {
            "name": form["name"],
            "kind": form["kind"],
            "time_zone": zone,
            "tags": form["tags"] or [],
            "agent_ids": agent_ids,
            "check_ids": check_ids,
            "include_dependents": form["include_dependents"],
            "show_on_status_pages": form["show_on_status_pages"],
            "public_text": form["public_text"].strip() or None,
        }
        if form["kind"] == MaintenanceWindowKind.WEEKLY:
            unit = _UNITS.get(form["duration_unit"])
            if unit is None or form["duration"] is None:
                raise ValueError("Say how long it stays open, in hours or minutes")
            if not form["days"]:
                raise ValueError("Choose the days it opens on")
            return sent | {
                "days": form["days"],
                "start_time": form["start_time"][:5],
                "duration_minutes": form["duration"] * unit,
            }
        ends_at = MaintenanceWindowsViewService._typed(form["ends_at"], zone, "Ends")
        if ends_at is None:
            raise ValueError("Say when it ends")
        return sent | {
            "starts_at": MaintenanceWindowsViewService._typed(
                form["starts_at"], zone, "Starts"
            ),
            "ends_at": ends_at,
        }

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession, current_user: AuthedUser, form: dict[str, Any]
    ) -> str:
        """Make the window; what to say of it.

        Raises:
            ValidationException: A field is not what a window takes.
        """
        try:
            data = MaintenanceWindowCreate(
                **await MaintenanceWindowsViewService._sent(db, form)
            )
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(value_error_message(e)) from None
        window = await MaintenanceWindowCoreService.create_window(
            db, data, current_user.username
        )
        return (
            f"Window saved. It covers {MaintenanceWindowsViewService._covers(window)}"
        )

    @staticmethod
    @spanned(ids=("window_id",))
    async def update(
        db: AsyncSession,
        current_user: AuthedUser,
        window_id: UUID,
        form: dict[str, Any],
        version: datetime,
    ) -> str:
        """Save the form, opened on the window as it was at `version`; what to say of
        the window. A time left as it was shown is left as it is: the form shows it to
        the minute.

        Raises:
            StaleMaintenanceWindowException: The window was changed or ended since.
            ValidationException: A field is not what a window takes.
        """
        stored = await MaintenanceWindowCoreService.get_window(db, window_id)
        try:
            sent = await MaintenanceWindowsViewService._sent(db, form)
            same_zone = sent["time_zone"] == stored.time_zone
            for name in ("starts_at", "ends_at"):
                shown = MaintenanceWindowsViewService._shown(
                    getattr(stored, name), stored.time_zone
                )
                if name in sent and shown and same_zone and form[name] == shown:
                    del sent[name]
            changes = MaintenanceWindowUpdate(**sent)
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(value_error_message(e)) from None
        window = await MaintenanceWindowCoreService.update_window(
            db, window_id, changes, current_user.username, drawn=version
        )
        return (
            f"Window saved. It covers {MaintenanceWindowsViewService._covers(window)}"
        )

    @staticmethod
    @spanned(ids=("window_id",))
    async def end(db: AsyncSession, current_user: AuthedUser, window_id: UUID) -> str:
        """Close it now; what to say of it."""
        window = await MaintenanceWindowCoreService.end_window(
            db, window_id, current_user.username
        )
        if window.kind == MaintenanceWindowKind.WEEKLY:
            return "Window closed. It opens again on its next day"
        return "Window closed"

    @staticmethod
    @spanned(ids=("window_id",))
    async def delete(
        db: AsyncSession, current_user: AuthedUser, window_id: UUID
    ) -> None:
        await MaintenanceWindowCoreService.delete_window(
            db, window_id, current_user.username
        )
