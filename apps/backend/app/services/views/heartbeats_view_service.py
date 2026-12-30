"""
Heartbeats view service - the heartbeat form, and the address shown for a job.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.heartbeat_schema import (
    DEFAULT_GRACE_SECONDS,
    HeartbeatCreate,
    HeartbeatResponse,
    HeartbeatUpdate,
)
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.views._heartbeat_address import address_calls
from app.services.views._heartbeat_schedule_form import (
    EVERY,
    heartbeat_schedule_preview,
    schedule_fields,
    typed_schedule,
)

# A length of time is typed in the largest unit it is whole in.
UNITS = {"days": 86_400, "hours": 3_600, "minutes": 60}


def _typed(seconds: int) -> tuple[int, str]:
    for unit, size in UNITS.items():
        if seconds % size == 0:
            return seconds // size, unit
    return max(1, round(seconds / 60)), "minutes"


def _seconds(form: dict[str, Any], name: str) -> int:
    """The field `name` in seconds; a unit the form does not offer is refused."""
    if form[name] is None:
        raise ValueError("Say how often the job runs")
    unit = UNITS.get(form[f"{name}_unit"])
    if unit is None:
        raise ValueError("Choose minutes, hours or days")
    return int(form[name]) * unit


def _lines(text: str) -> list[str] | None:
    """The lines typed, blank ones aside; None for none."""
    return [line.strip() for line in text.splitlines() if line.strip()] or None


class HeartbeatsViewService:
    """Context and form handling for heartbeats."""

    @staticmethod
    async def _form(
        db: AsyncSession,
        request: Request,
        action: str,
        beat: HeartbeatResponse | None,
        period: int,
        grace: int,
    ) -> dict[str, Any]:
        fields = (
            ("period", "Runs every", period, "How often the job runs"),
            (
                "grace",
                "May be late by",
                grace,
                "Longer than the time the job takes varies by",
            ),
        )
        return {
            "is_edit": beat is not None,
            "action": action,
            "display_name": beat.display_name if beat else "",
            "description": (beat.description if beat else None) or "",
            "tags": ", ".join(beat.tags) if beat else "",
            "enabled": beat.enabled if beat else True,
            "depends_on_check_id": beat.depends_on_check_id if beat else None,
            "eligible_parent_checks": (
                await CheckDependencyCoreService.list_eligible_parent_rows(
                    db, exclude_check_id=beat.id if beat else None
                )
            ),
            "units": list(UNITS),
            "schedule": {
                **schedule_fields(beat),
                "preview_url": request.url_for("heartbeats.schedule_preview").path,
            },
            "of_calls": HeartbeatsViewService._of_calls(beat),
            "spans": [
                {
                    "name": name,
                    "label": label,
                    "help": text,
                    "value": _typed(seconds)[0],
                    "unit": _typed(seconds)[1],
                }
                for name, label, seconds, text in fields
            ],
        }

    @staticmethod
    def _of_calls(beat: HeartbeatResponse | None) -> dict[str, Any]:
        """What the form shows of the settings of its calls and runs."""
        limit = beat.max_run_seconds if beat else None
        value, unit = _typed(limit) if limit else ("", "hours")
        return {
            "max_run": value,
            "max_run_unit": unit,
            "tell_unusual_runs": beat.tell_unusual_runs if beat else False,
            "must_contain": "\n".join(beat.must_contain) if beat else "",
            "must_not_contain": "\n".join(beat.must_not_contain) if beat else "",
        }

    @staticmethod
    async def build_new_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The empty form."""
        return {
            "current_user": current_user,
            "form": await HeartbeatsViewService._form(
                db,
                request,
                request.url_for("heartbeats.create").path,
                None,
                UNITS["days"],
                DEFAULT_GRACE_SECONDS,
            ),
        }

    @staticmethod
    def build_preview_context(
        current_user: AuthedUser, typed: dict[str, Any]
    ) -> dict[str, Any]:
        """The next times of the schedule being typed."""
        return {
            "current_user": current_user,
            "preview": heartbeat_schedule_preview(typed),
        }

    @staticmethod
    async def build_edit_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        heartbeat_id: UUID,
    ) -> dict[str, Any]:
        """The form of one heartbeat (raises CheckNotFoundException)."""
        beat = await AdminHeartbeatCoreService.get_heartbeat(
            db, UserRole.EDITOR, heartbeat_id
        )
        return {
            "current_user": current_user,
            "form": await HeartbeatsViewService._form(
                db,
                request,
                request.url_for("heartbeats.update", heartbeat_id=heartbeat_id).path,
                beat,
                beat.period_seconds,
                beat.grace_seconds,
            ),
        }

    @staticmethod
    def _sent(form: dict[str, Any]) -> dict[str, Any]:
        when = (
            {"period_seconds": _seconds(form, "period")}
            if form["runs"] == EVERY
            else {"schedule": typed_schedule(form)}
        )
        return {
            "display_name": form["display_name"],
            **when,
            "grace_seconds": _seconds(form, "grace"),
            "description": form["description"] or None,
            "tags": [tag.strip() for tag in form["tags"].split(",") if tag.strip()],
            "enabled": form["enabled"],
            "depends_on_check_id": form["depends_on_check_id"],
            "max_run_seconds": _seconds(form, "max_run") if form["max_run"] else None,
            "tell_unusual_runs": form["tell_unusual_runs"],
            "must_contain": _lines(form["must_contain"]),
            "must_not_contain": _lines(form["must_not_contain"]),
        }

    @staticmethod
    def _ready(
        current_user: AuthedUser, beat: HeartbeatResponse, title: str, next_step: str
    ) -> dict[str, Any]:
        return {
            "current_user": current_user,
            "heartbeat": {
                "title": title,
                "display_name": beat.display_name,
                "next_step": next_step,
                "calls": address_calls(beat.ping_path or "", "heartbeat-new"),
            },
        }

    @staticmethod
    async def create(
        db: AsyncSession, current_user: AuthedUser, form: dict[str, Any]
    ) -> dict[str, Any]:
        """Make it, and say what the job is to call.

        Raises:
            ValueError: A field is not what a heartbeat takes.
        """
        beat = await AdminHeartbeatCoreService.create_heartbeat(
            db, UserRole.EDITOR, HeartbeatCreate(**HeartbeatsViewService._sent(form))
        )
        return HeartbeatsViewService._ready(
            current_user,
            beat,
            "Heartbeat created",
            "Add the second command to the end of the job, so it runs only when the job "
            "succeeds; the others say more. The check stays unknown until the job first "
            "ends.",
        )

    @staticmethod
    async def update(
        db: AsyncSession, heartbeat_id: UUID, form: dict[str, Any]
    ) -> None:
        """Save the form.

        Raises:
            ValueError: A field is not what a heartbeat takes.
            CheckNotFoundException: No heartbeat has this id.
        """
        await AdminHeartbeatCoreService.update_heartbeat(
            db,
            UserRole.EDITOR,
            heartbeat_id,
            HeartbeatUpdate(**HeartbeatsViewService._sent(form)),
        )

    @staticmethod
    async def replace_address(
        db: AsyncSession, current_user: AuthedUser, heartbeat_id: UUID
    ) -> dict[str, Any]:
        """Give it a new address, and show it (raises CheckNotFoundException)."""
        beat = await AdminHeartbeatCoreService.replace_address(
            db, UserRole.EDITOR, heartbeat_id
        )
        return HeartbeatsViewService._ready(
            current_user,
            beat,
            "New address",
            "The old address is refused from now on. Put this one in the job before its "
            "next run, or the check goes down.",
        )
