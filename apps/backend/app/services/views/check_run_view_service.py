"""
Check run view service - the form's check tried, a saved one run now, and any run as
it stands.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_config import UNSET_RUNS_AS
from app.core.exceptions import NotFoundException
from app.core.telemetry import record_exception_in_span, spanned
from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.check_run_schema import CheckRunResponse
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_run_core_service import CheckRunCoreService
from app.services.views._check_run import (
    asked_response,
    choice_response,
    refusal_response,
    run_response,
)
from app.web.check_form_data import as_shown, created_check

_GONE = (
    "This run is no longer kept: it ended over an hour ago, or its check or agent was "
    "deleted"
)


class CheckRunViewService:
    """The runs a person asks for from the check form and panel, and their progress."""

    @staticmethod
    @spanned()
    async def try_form(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        form_kwargs: dict[str, Any],
        *,
        shown_id: UUID | None = None,
    ) -> Response:
        """Try the check the form holds, saving nothing: on the agent it names, or
        for an edit on that of the check it shows (`shown_id`, a clone's source too),
        which it does not. Nothing reads its name, so any the form holds will do."""

        async def ask() -> CheckRunResponse:
            tried = {**form_kwargs, "display_name": "test"}
            if shown_id is not None:
                shown = await CheckApiCoreService.get_check_view(
                    db, shown_id, include_script_code=True
                )
                tried = as_shown(tried, shown)
                tried.setdefault("agent_id", shown.agent_id)
                # Left blank, a save keeps the script, and a clone takes its source's,
                # unless a shared one is chosen in its place.
                if not tried.get("script_ref"):
                    tried["script_code"] = tried["script_code"] or shown.script_code
                # Left blank, a saved check has none, and runs at the agent's own.
                tried["timeout_seconds"] = tried["timeout_seconds"] or str(
                    UNSET_RUNS_AS["timeout_seconds"]
                )
            return await CheckRunCoreService.ask_to_test(
                db,
                tried["agent_id"],
                created_check(tried),
                asker_id=current_user.id,
                actor_is_admin=current_user.role == UserRole.ADMIN,
                token_id=None,
            )

        return await asked_response(request, current_user, ask)

    @staticmethod
    @spanned(ids=("agent_id", "check_id"))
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
    @spanned(ids=("run_id",))
    async def status(
        db: AsyncSession, request: Request, current_user: AuthedUser, run_id: UUID
    ) -> Response:
        """The run as it stands. One that is gone says so and asks no more: an error
        would leave the partial asking every second."""
        try:
            run = await CheckRunCoreService.read(
                db,
                run_id,
                reader_id=current_user.id,
                reads_any=current_user.role == UserRole.ADMIN,
            )
        except NotFoundException as exc:
            record_exception_in_span(exc)
            return refusal_response(request, current_user, _GONE)
        return run_response(request, current_user, run)
