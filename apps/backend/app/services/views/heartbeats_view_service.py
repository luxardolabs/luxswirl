"""
Heartbeats view service - the heartbeat form, and the address shown for a job.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.heartbeat_schema import (
    HeartbeatCreate,
    HeartbeatResponse,
    HeartbeatUpdate,
)
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService
from app.services.views._heartbeat_address import address_calls
from app.services.views._heartbeat_schedule_form import heartbeat_schedule_preview
from app.services.views._heartbeat_settings_form import settings_fields, settings_sent

_DEPENDS_ON_HELP = (
    "A check of the host the job runs on. When that check, or anything it depends on, was "
    "down as the call was due, the missed call is not told: the host's own alert is. A "
    "failure the job reports itself always is."
)


class HeartbeatsViewService:
    """Context and form handling for heartbeats."""

    @staticmethod
    @spanned()
    async def _form(
        db: AsyncSession,
        request: Request,
        action: str,
        beat: HeartbeatResponse | None,
    ) -> dict[str, Any]:
        return {
            "is_edit": beat is not None,
            "action": action,
            "display_name": beat.display_name if beat else "",
            "description": (beat.description if beat else None) or "",
            "enabled": beat.enabled if beat else True,
            **await settings_fields(
                db,
                request,
                beat,
                exclude_check_id=beat.id if beat else None,
                depends_on_help=_DEPENDS_ON_HELP,
            ),
        }

    @staticmethod
    @spanned()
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
    @spanned()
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
            ),
        }

    @staticmethod
    def _sent(form: dict[str, Any]) -> dict[str, Any]:
        return {
            "display_name": form["display_name"],
            "description": form["description"] or None,
            "enabled": form["enabled"],
            **settings_sent(form),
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
    @spanned()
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
    @spanned()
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
    @spanned()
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
