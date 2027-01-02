"""
Shared scripts router - web UI for the synthetic scripts several checks run.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.exceptions import value_error_message
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.shared_scripts_view_service import SharedScriptsViewService
from app.web.deps import AdminUserWeb
from app.web.hx_responses import hx_empty_with_toast
from app.web.render import error_partial
from app.web.shared_script_form import SharedScriptFields
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Scripts"], include_in_schema=False)

_FORM = "partials/settings/scripts/script_form_panel.html"
_SAVED: dict[str, Any] = {"closeSidePanel": {}, "refreshPage": {}}


@router.get("/settings/scripts", response_class=HTMLResponse, name="scripts.index")
async def scripts_page(
    request: Request,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Every shared script, with what a change of it reaches."""
    enrich_span_from_user(current_user)
    context = await SharedScriptsViewService.build_page_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, "pages/settings/scripts.html", context)


@router.get("/settings/scripts/new", response_class=HTMLResponse, name="scripts.new")
async def new_script(
    request: Request,
    current_user: AdminUserWeb,
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    context = SharedScriptsViewService.build_new_context(request, current_user)
    return templates.TemplateResponse(request, _FORM, context)


@router.post("/settings/scripts", response_class=HTMLResponse, name="scripts.create")
async def create_script(
    request: Request,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[SharedScriptFields, Depends()],
) -> Response:
    """Keep a new shared script."""
    enrich_span_from_user(current_user)
    try:
        await SharedScriptsViewService.create(
            db, current_user, fields.name, fields.as_dict()
        )
    except ValueError as e:
        return error_partial(
            request,
            current_user,
            value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return hx_empty_with_toast("Script saved", extra_events=_SAVED)


@router.get(
    "/settings/scripts/{script_id}/edit",
    response_class=HTMLResponse,
    name="scripts.edit",
)
async def edit_script(
    request: Request,
    script_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one shared script."""
    enrich_span_from_user(current_user)
    context = await SharedScriptsViewService.build_edit_context(
        db, request, current_user, script_id
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/settings/scripts/{script_id}", response_class=HTMLResponse, name="scripts.update"
)
async def update_script(
    request: Request,
    script_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[SharedScriptFields, Depends()],
) -> Response:
    """Save the form: new code runs in every check that names it."""
    enrich_span_from_user(current_user)
    try:
        await SharedScriptsViewService.update(
            db, current_user, script_id, fields.as_dict(), fields.drawn
        )
    except ValueError as e:
        return error_partial(
            request,
            current_user,
            value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return hx_empty_with_toast("Script saved", extra_events=_SAVED)


@router.delete(
    "/settings/scripts/{script_id}", response_class=HTMLResponse, name="scripts.delete"
)
async def delete_script(
    script_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Delete a shared script no check runs."""
    enrich_span_from_user(current_user)
    await SharedScriptsViewService.delete(db, current_user, script_id)
    return hx_empty_with_toast("Script deleted")
