"""
Shared scripts view service - the scripts page and the form that makes or changes one.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.shared_script_schema import SharedScriptCreate, SharedScriptUpdate
from app.services.core.shared_script_core_service import SharedScriptCoreService

# The most scripts the page shows, a card each.
_SHOWN = 200


class SharedScriptsViewService:
    """Context and form handling for shared scripts."""

    @staticmethod
    @spanned()
    async def build_page_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The page: every shared script, with how many checks and agents run it."""
        page = await SharedScriptCoreService.list_scripts(db, page=1, per_page=_SHOWN)
        return {
            "current_user": current_user,
            "scripts": [
                {
                    "script": script,
                    "edit_url": request.url_for(
                        "scripts.edit", script_id=script.id
                    ).path,
                    "delete_url": request.url_for(
                        "scripts.delete", script_id=script.id
                    ).path,
                }
                for script in page.items
            ],
            "total": page.total,
            "page_title": "Settings - Scripts",
            "new_url": request.url_for("scripts.new").path,
        }

    @staticmethod
    def build_new_context(request: Request, current_user: AuthedUser) -> dict[str, Any]:
        """The empty form."""
        return {
            "current_user": current_user,
            "script": None,
            "action": request.url_for("scripts.create").path,
        }

    @staticmethod
    @spanned(ids=("script_id",))
    async def build_edit_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, script_id: UUID
    ) -> dict[str, Any]:
        """The form of one script (raises ScriptNotFoundException)."""
        script = await SharedScriptCoreService.get_script(db, script_id)
        return {
            "current_user": current_user,
            "script": script,
            "drawn": SharedScriptCoreService.shown(
                script.script_code, script.description
            ),
            "action": request.url_for("scripts.update", script_id=script_id).path,
        }

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession, current_user: AuthedUser, name: str, form: dict[str, Any]
    ) -> None:
        """Raises ValueError for a field no script takes."""
        await SharedScriptCoreService.create_script(
            db,
            current_user.username,
            SharedScriptCreate(name=name, **form),
            actor_is_admin=current_user.role == UserRole.ADMIN,
        )

    @staticmethod
    @spanned(ids=("script_id",))
    async def update(
        db: AsyncSession,
        current_user: AuthedUser,
        script_id: UUID,
        form: dict[str, Any],
        drawn: str,
    ) -> None:
        """Save the form as it was drawn from the script that showed `drawn`. Raises
        ValueError for a field no script takes, or when the script changed since."""
        await SharedScriptCoreService.update_script(
            db,
            current_user.username,
            script_id,
            SharedScriptUpdate(**form),
            actor_is_admin=current_user.role == UserRole.ADMIN,
            drawn=drawn,
        )

    @staticmethod
    @spanned(ids=("script_id",))
    async def delete(
        db: AsyncSession, current_user: AuthedUser, script_id: UUID
    ) -> None:
        """Raises ScriptInUseException while a check runs it."""
        await SharedScriptCoreService.delete_script(
            db, script_id, actor_is_admin=current_user.role == UserRole.ADMIN
        )
