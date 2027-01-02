"""
Heartbeat groups view service - the groups page, a group's panel, and its form.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.heartbeat_words import allowed_text
from app.core.telemetry import spanned
from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.heartbeat_group_schema import (
    DEFAULT_MAX_HEARTBEATS,
    HeartbeatGroupCreate,
    HeartbeatGroupDefaults,
    HeartbeatGroupResponse,
    HeartbeatGroupSummary,
    HeartbeatGroupUpdate,
)
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from app.services.views._heartbeat_activity import standing_text
from app.services.views._heartbeat_schedule_form import schedule_text
from app.services.views._heartbeat_settings_form import settings_fields, settings_sent

_DEPENDS_ON_HELP = (
    "What every host needs, their router or backup server for one: a call missed while it "
    "was down is not told. The check of one host is set on that host's heartbeat."
)


def _count(number: int, noun: str = "heartbeat") -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _calls(ping_path: str, panel: str) -> list[dict[str, str]]:
    """The commands every host runs. `panel` names the panel that shows them: Copy
    takes an element by its id."""
    # In double quotes: the shell puts the host's own name in, and keeps the `?`.
    named = f"{ping_path}/$(hostname)"
    return [
        {
            "when": "When the job ends well",
            "before": "",
            "path": f"{named}?create=1",
            "element_id": f"{panel}-ran",
        },
        {
            "when": "Right after the job, whichever way it ended: a failure is told of at "
            "once",
            # Kept first: `$(hostname)` sets `$?` anew, so a failure would read as 0.
            "before": "ended=$?; ",
            "path": f"{named}/$ended?create=1",
            "element_id": f"{panel}-exit",
        },
    ]


class HeartbeatGroupsViewService:
    """Context and form handling for heartbeat groups."""

    @staticmethod
    def _expected(group: HeartbeatGroupSummary) -> str:
        when = (
            schedule_text(group.defaults.schedule)
            if group.defaults.schedule
            else f"every {allowed_text(group.defaults.period_seconds or 0)}"
        )
        return f"{when}, up to {allowed_text(group.defaults.grace_seconds)} late"

    @staticmethod
    @spanned()
    async def build_page_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        *,
        page: int,
        per_page: int,
    ) -> dict[str, Any]:
        """The groups page."""
        groups = await HeartbeatGroupCoreService.list_groups(
            db, UserRole(current_user.role), page=page, per_page=per_page
        )
        list_url = request.url_for("heartbeat_groups.index").path
        return {
            "current_user": current_user,
            "page_title": "Heartbeat groups",
            "list_url": list_url,
            "status_url": request.url_for("dashboard.index").path,
            "new_url": request.url_for("heartbeat_groups.new").path,
            "page": groups,
            "columns": [
                {"label": "Group"},
                {"label": "Heartbeats"},
                {"label": "A new one runs"},
                {"label": "Key"},
                {"label": ""},
            ],
            "groups": [
                {
                    "group": group,
                    "expected": HeartbeatGroupsViewService._expected(group),
                    "is_full": group.heartbeat_count >= group.max_heartbeats,
                    "url": request.url_for(
                        "heartbeat_groups.show", group_id=group.id
                    ).path,
                }
                for group in groups.items
            ],
            "earlier_url": (
                f"{list_url}?page={groups.page - 1}&per_page={per_page}"
                if groups.page > 1
                else None
            ),
            "later_url": (
                f"{list_url}?page={groups.page + 1}&per_page={per_page}"
                if groups.has_next
                else None
            ),
        }

    @staticmethod
    def _panel(
        request: Request,
        current_user: AuthedUser,
        group: HeartbeatGroupResponse,
        notice: str | None = None,
    ) -> dict[str, Any]:
        def u(name: str) -> str:
            return request.url_for(name, group_id=group.id).path

        held = _count(group.heartbeat_count)
        return {
            "current_user": current_user,
            "group": group,
            "notice": notice,
            "expected": HeartbeatGroupsViewService._expected(group),
            "standing": standing_text(group.defaults),
            "is_full": group.heartbeat_count >= group.max_heartbeats,
            "calls": (
                # A panel with a new key can lie over one with the old.
                _calls(group.ping_path, "group-new" if notice else "group-now")
                if group.ping_path
                else []
            ),
            "members": [
                {
                    "beat": beat,
                    "state": "late" if beat.late else beat.latest_status,
                    "url": request.url_for("checks.show", check_id=beat.check_id).path,
                }
                for beat in group.heartbeats
            ],
            "held": held,
            "revoking": (
                "Revoking refuses every job that calls with this key at once, so "
                f"{held} will go down as the next calls are missed, unless the "
                "jobs call each heartbeat's own address."
            ),
            "deleting": (
                f"{held} will stay, with the history, each at an address of its own. "
                "The jobs that call with this key are refused at once."
            ),
            "urls": {
                "edit": u("heartbeat_groups.edit"),
                "replace_key": u("heartbeat_groups.replace_key"),
                "revoke_key": u("heartbeat_groups.revoke_key"),
                "delete": u("heartbeat_groups.delete"),
            },
        }

    @staticmethod
    @spanned(ids=("group_id",))
    async def build_panel_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, group_id: UUID
    ) -> dict[str, Any]:
        """One group's panel (raises NotFoundException)."""
        return HeartbeatGroupsViewService._panel(
            request,
            current_user,
            await HeartbeatGroupCoreService.get_group(
                db, UserRole(current_user.role), group_id
            ),
        )

    @staticmethod
    @spanned()
    async def _form(
        db: AsyncSession,
        request: Request,
        action: str,
        group: HeartbeatGroupResponse | None,
    ) -> dict[str, Any]:
        lost = "The check chosen here was deleted. "
        return {
            "is_edit": group is not None,
            "action": action,
            "name": group.name if group else "",
            "description": (group.description if group else None) or "",
            "max_heartbeats": group.max_heartbeats if group else DEFAULT_MAX_HEARTBEATS,
            **await settings_fields(
                db,
                request,
                group.defaults if group else None,
                depends_on_help=(lost if group and group.parent_deleted else "")
                + _DEPENDS_ON_HELP,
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
            "form": await HeartbeatGroupsViewService._form(
                db,
                request,
                request.url_for("heartbeat_groups.create").path,
                None,
            ),
        }

    @staticmethod
    @spanned(ids=("group_id",))
    async def build_edit_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, group_id: UUID
    ) -> dict[str, Any]:
        """The form of one group (raises NotFoundException)."""
        group = await HeartbeatGroupCoreService.get_group(db, UserRole.EDITOR, group_id)
        return {
            "current_user": current_user,
            "form": await HeartbeatGroupsViewService._form(
                db,
                request,
                request.url_for("heartbeat_groups.update", group_id=group_id).path,
                group,
            ),
        }

    @staticmethod
    def _sent(
        form: dict[str, Any], kept: HeartbeatGroupDefaults | None
    ) -> dict[str, Any]:
        """What the form sends. What it does not show of the defaults, set over the admin
        API, stays as it is `kept`."""
        unseen = {"description", "enabled"}
        return {
            "name": form["name"],
            "description": form["description"] or None,
            "max_heartbeats": form["max_heartbeats"],
            "defaults": {
                **(kept.model_dump(include=unseen) if kept else {}),
                **settings_sent(form),
            },
        }

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        form: dict[str, Any],
    ) -> dict[str, Any]:
        """Make it, and show what its jobs are to call.

        Raises:
            ValueError: A field is not what a group takes.
            DuplicateResourceException: Another has its name.
        """
        group = await HeartbeatGroupCoreService.create_group(
            db,
            UserRole.EDITOR,
            HeartbeatGroupCreate(**HeartbeatGroupsViewService._sent(form, None)),
        )
        return HeartbeatGroupsViewService._panel(
            request,
            current_user,
            group,
            "Put one of these at the end of the job, the same line on every host. Each "
            "host's heartbeat is made by its first call.",
        )

    @staticmethod
    @spanned(ids=("group_id",))
    async def update(db: AsyncSession, group_id: UUID, form: dict[str, Any]) -> None:
        """Save the form.

        Raises:
            ValueError: A field is not what a group takes.
            NotFoundException: No group has this id.
            DuplicateResourceException: Another has the name.
        """
        group = await HeartbeatGroupCoreService.get_group(db, UserRole.EDITOR, group_id)
        await HeartbeatGroupCoreService.update_group(
            db,
            UserRole.EDITOR,
            group_id,
            HeartbeatGroupUpdate(
                **HeartbeatGroupsViewService._sent(form, group.defaults)
            ),
        )

    @staticmethod
    @spanned(ids=("group_id",))
    async def replace_key(
        db: AsyncSession, request: Request, current_user: AuthedUser, group_id: UUID
    ) -> dict[str, Any]:
        """Give it a new key, and show it (raises NotFoundException)."""
        group = await HeartbeatGroupCoreService.replace_key(
            db, UserRole.EDITOR, group_id
        )
        return HeartbeatGroupsViewService._panel(
            request,
            current_user,
            group,
            "The old key is refused from now on. Put this one in every job of the group "
            "before its next run, or its heartbeat goes down.",
        )

    @staticmethod
    @spanned(ids=("group_id",))
    async def revoke_key(
        db: AsyncSession, request: Request, current_user: AuthedUser, group_id: UUID
    ) -> dict[str, Any]:
        """Refuse its key, and show the group without one (raises NotFoundException)."""
        group = await HeartbeatGroupCoreService.revoke_key(
            db, UserRole.EDITOR, group_id
        )
        return HeartbeatGroupsViewService._panel(
            request, current_user, group, "The key is refused from now on."
        )

    @staticmethod
    @spanned(ids=("group_id",))
    async def delete(db: AsyncSession, group_id: UUID) -> str:
        """Delete it, and say what became of its heartbeats (raises
        NotFoundException)."""
        kept = await HeartbeatGroupCoreService.delete_group(db, group_id)
        return f"Group deleted. {_count(kept)} stayed" if kept else "Group deleted"
