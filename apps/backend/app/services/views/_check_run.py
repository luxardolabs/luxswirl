"""What the check run partial shows: a run as it stands, or why none was asked for."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from fastapi import Request, status
from fastapi.responses import Response
from pydantic import ValidationError

from app.core.exceptions import LuxSwirlException, validation_message
from app.schemas.auth_schema import AuthedUser
from app.schemas.check_run_schema import CheckRunResponse
from app.web.templates import templates

_PARTIAL = "partials/checks/check_run.html"


def run_response(
    request: Request, current_user: AuthedUser, run: CheckRunResponse
) -> Response:
    """The run, which asks for itself again while it is open."""
    context: dict[str, Any] = {
        "current_user": current_user,
        "run": run,
        "refusal": None,
        "run_url": (
            request.url_for("checks.run_status", run_id=run.id).path
            if run.finished_at is None
            else None
        ),
    }
    return templates.TemplateResponse(request, _PARTIAL, context)


def refusal_response(
    request: Request,
    current_user: AuthedUser,
    refusal: str,
    code: int = status.HTTP_200_OK,
) -> Response:
    """Why there is no run to show; it asks for nothing."""
    return templates.TemplateResponse(
        request,
        _PARTIAL,
        {
            "current_user": current_user,
            "run": None,
            "refusal": refusal,
            "run_url": None,
        },
        status_code=code,
    )


def choice_response(
    request: Request,
    current_user: AuthedUser,
    check_id: UUID,
    agents: dict[UUID, str],
) -> Response:
    """The `agents` that run the check, for one to be chosen to run it now."""
    return templates.TemplateResponse(
        request,
        "partials/checks/check_run_agent.html",
        {
            "current_user": current_user,
            "run_url": request.url_for("checks.run", check_id=check_id).path,
            "agents": agents,
        },
    )


async def asked_response(
    request: Request,
    current_user: AuthedUser,
    ask: Callable[[], Awaitable[CheckRunResponse]],
) -> Response:
    """The run `ask` makes, or its refusal, shown where the run would be: the form
    stays as it is, to be put right."""
    try:
        return run_response(request, current_user, await ask())
    except LuxSwirlException as refused:
        refusal, code = refused.message, refused.status_code
    except ValidationError as refused:
        refusal = validation_message(refused)
        code = status.HTTP_422_UNPROCESSABLE_CONTENT
    shown = refusal_response(request, current_user, refusal, code)
    shown.headers["HX-Error-Swap"] = "true"
    return shown
