"""
Heartbeats router - web UI for the checks whose job calls the server.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.exceptions import ValidationException, value_error_message
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.heartbeats_view_service import HeartbeatsViewService
from app.web.deps import EditorUserWeb
from app.web.heartbeat_form import HeartbeatFields, ScheduleFields
from app.web.hx_responses import hx_empty_with_toast
from app.web.render import error_partial
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Heartbeats"], include_in_schema=False)

_READY = "partials/panels/heartbeats/heartbeat_ready_panel.html"
_FORM = "partials/panels/heartbeats/heartbeat_form_panel.html"


@router.get("/heartbeats/new", response_class=HTMLResponse, name="heartbeats.new")
async def new_heartbeat(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    context = await HeartbeatsViewService.build_new_context(db, request, current_user)
    return templates.TemplateResponse(request, _FORM, context)


@router.get(
    "/heartbeats/schedule-preview",
    response_class=HTMLResponse,
    name="heartbeats.schedule_preview",
)
async def preview_schedule(
    request: Request,
    current_user: EditorUserWeb,
    fields: Annotated[ScheduleFields, Depends()],
) -> HTMLResponse:
    """When the schedule being typed comes next."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/panels/heartbeats/heartbeat_next_times.html",
        HeartbeatsViewService.build_preview_context(current_user, fields.as_dict()),
    )


@router.post("/heartbeats", response_class=HTMLResponse, name="heartbeats.create")
async def create_heartbeat(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[HeartbeatFields, Depends()],
) -> Response:
    """Make a heartbeat and show the address its job is to call."""
    enrich_span_from_user(current_user)
    try:
        context = await HeartbeatsViewService.create(db, current_user, fields.as_dict())
    except (ValueError, ValidationException) as e:
        return error_partial(
            request,
            current_user,
            e.message if isinstance(e, ValidationException) else value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return templates.TemplateResponse(request, _READY, context)


@router.get(
    "/heartbeats/{heartbeat_id}/edit",
    response_class=HTMLResponse,
    name="heartbeats.edit",
)
async def edit_heartbeat(
    request: Request,
    heartbeat_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one heartbeat."""
    enrich_span_from_user(current_user)
    context = await HeartbeatsViewService.build_edit_context(
        db, request, current_user, heartbeat_id
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/heartbeats/{heartbeat_id}",
    response_class=HTMLResponse,
    name="heartbeats.update",
)
async def update_heartbeat(
    request: Request,
    heartbeat_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[HeartbeatFields, Depends()],
) -> Response:
    """Save the form."""
    enrich_span_from_user(current_user)
    try:
        await HeartbeatsViewService.update(db, heartbeat_id, fields.as_dict())
    except (ValueError, ValidationException) as e:
        return error_partial(
            request,
            current_user,
            e.message if isinstance(e, ValidationException) else value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return hx_empty_with_toast(
        "Heartbeat saved", extra_events={"closeSidePanel": {}, "refreshPage": {}}
    )


@router.post(
    "/heartbeats/{heartbeat_id}/replace-address",
    response_class=HTMLResponse,
    name="heartbeats.replace_address",
)
async def replace_heartbeat_address(
    request: Request,
    heartbeat_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Give it a new address and show it."""
    enrich_span_from_user(current_user)
    context = await HeartbeatsViewService.replace_address(
        db, current_user, heartbeat_id
    )
    return templates.TemplateResponse(request, _READY, context)
