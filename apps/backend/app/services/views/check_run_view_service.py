"""
Check run view service - a saved check run now, and any run as it stands.
"""

from uuid import UUID

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.services.core.check_run_core_service import CheckRunCoreService
from app.services.views._check_run import asked_response, choice_response, run_response


class CheckRunViewService:
    """The runs a person asks for from the check panel, and their progress."""

    @staticmethod
    async def run_now(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        check_id: UUID,
        agent_id: UUID | None,
    ) -> Response:
        """Ask the check's agent to run it, or which of its agents is to."""
        if agent_id is None and (
            agents := await CheckRunCoreService.agents_to_choose(db, check_id)
        ):
            return choice_response(request, current_user, check_id, agents)
        return await asked_response(
            request,
            current_user,
            lambda: CheckRunCoreService.ask_to_run(
                db,
                check_id,
                agent_id=agent_id,
                asker_id=current_user.id,
                actor_is_admin=current_user.role == UserRole.ADMIN,
                token_id=None,
            ),
        )

    @staticmethod
    async def status(
        db: AsyncSession, request: Request, current_user: AuthedUser, run_id: UUID
    ) -> Response:
        """The run as it stands."""
        return run_response(
            request,
            current_user,
            await CheckRunCoreService.read(
                db,
                run_id,
                reader_id=current_user.id,
                reads_any=current_user.role == UserRole.ADMIN,
            ),
        )
