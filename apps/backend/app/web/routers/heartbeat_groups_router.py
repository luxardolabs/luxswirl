"""
Heartbeat groups router - web UI for the keys that the jobs of many machines share.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.exceptions import ValidationException, value_error_message
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.services.views.heartbeat_groups_view_service import HeartbeatGroupsViewService
from app.web.deps import CurrentUserWeb, EditorUserWeb
from app.web.heartbeat_form import HeartbeatGroupFields
from app.web.hx_responses import hx_empty_with_toast
from app.web.render import error_partial
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Heartbeats"], include_in_schema=False)

_PANEL = "partials/panels/heartbeats/heartbeat_group_panel.html"
_FORM = "partials/panels/heartbeats/heartbeat_group_form_panel.html"
_DONE: dict[str, Any] = {"closeSidePanel": {}, "refreshPage": {}}


@router.get(
    "/heartbeat-groups", response_class=HTMLResponse, name="heartbeat_groups.index"
)
async def heartbeat_groups_page(
    request: Request,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=10, le=200)] = 50,
) -> HTMLResponse:
    """Every group, with how many heartbeats it holds."""
    enrich_span_from_user(current_user)
    context = await HeartbeatGroupsViewService.build_page_context(
        db, request, current_user, page=page, per_page=per_page
    )
    return templates.TemplateResponse(request, "pages/heartbeat_groups.html", context)


@router.get(
    "/heartbeat-groups/new", response_class=HTMLResponse, name="heartbeat_groups.new"
)
async def new_heartbeat_group(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    context = await HeartbeatGroupsViewService.build_new_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/heartbeat-groups", response_class=HTMLResponse, name="heartbeat_groups.create"
)
async def create_heartbeat_group(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[HeartbeatGroupFields, Depends()],
) -> Response:
    """Make a group and show what its jobs are to call."""
    enrich_span_from_user(current_user)
    try:
        context = await HeartbeatGroupsViewService.create(
            db, request, current_user, fields.as_dict()
        )
    except (ValueError, ValidationException) as e:
        return error_partial(
            request,
            current_user,
            e.message if isinstance(e, ValidationException) else value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return templates.TemplateResponse(request, _PANEL, context)


@router.get(
    "/heartbeat-groups/{group_id}",
    response_class=HTMLResponse,
    name="heartbeat_groups.show",
)
async def heartbeat_group_panel(
    request: Request,
    group_id: UUID,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """One group: its key for an editor, and every heartbeat the key made."""
    enrich_span_from_user(current_user)
    context = await HeartbeatGroupsViewService.build_panel_context(
        db, request, current_user, group_id
    )
    return templates.TemplateResponse(request, _PANEL, context)


@router.get(
    "/heartbeat-groups/{group_id}/edit",
    response_class=HTMLResponse,
    name="heartbeat_groups.edit",
)
async def edit_heartbeat_group(
    request: Request,
    group_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one group."""
    enrich_span_from_user(current_user)
    context = await HeartbeatGroupsViewService.build_edit_context(
        db, request, current_user, group_id
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/heartbeat-groups/{group_id}",
    response_class=HTMLResponse,
    name="heartbeat_groups.update",
)
async def update_heartbeat_group(
    request: Request,
    group_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[HeartbeatGroupFields, Depends()],
) -> Response:
    """Save the form."""
    enrich_span_from_user(current_user)
    try:
        await HeartbeatGroupsViewService.update(db, group_id, fields.as_dict())
    except (ValueError, ValidationException) as e:
        return error_partial(
            request,
            current_user,
            e.message if isinstance(e, ValidationException) else value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return hx_empty_with_toast("Group saved", extra_events=_DONE)


@router.post(
    "/heartbeat-groups/{group_id}/replace-key",
    response_class=HTMLResponse,
    name="heartbeat_groups.replace_key",
)
async def replace_heartbeat_group_key(
    request: Request,
    group_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Give it a new key and show it."""
    enrich_span_from_user(current_user)
    context = await HeartbeatGroupsViewService.replace_key(
        db, request, current_user, group_id
    )
    return templates.TemplateResponse(request, _PANEL, context)


@router.post(
    "/heartbeat-groups/{group_id}/revoke-key",
    response_class=HTMLResponse,
    name="heartbeat_groups.revoke_key",
)
async def revoke_heartbeat_group_key(
    request: Request,
    group_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Refuse its key from now on."""
    enrich_span_from_user(current_user)
    context = await HeartbeatGroupsViewService.revoke_key(
        db, request, current_user, group_id
    )
    return templates.TemplateResponse(request, _PANEL, context)


@router.delete(
    "/heartbeat-groups/{group_id}",
    response_class=HTMLResponse,
    name="heartbeat_groups.delete",
)
async def delete_heartbeat_group(
    group_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete the group; its heartbeats stay."""
    enrich_span_from_user(current_user)
    said = await HeartbeatGroupsViewService.delete(db, group_id)
    return hx_empty_with_toast(said, extra_events=_DONE)
