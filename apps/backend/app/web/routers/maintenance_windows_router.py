"""
Maintenance windows router - web UI for planned work, while which notifications are held.

Any signed-in user reads the page; every change is an editor's.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.query_params import MaintenanceStateFilter, PerPageFilter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.services.views.maintenance_windows_view_service import (
    MaintenanceWindowsViewService,
)
from app.web.deps import CurrentUserWeb, EditorUserWeb
from app.web.hx_responses import hx_empty_with_toast
from app.web.maintenance_window_form import MaintenanceWindowFields
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Maintenance windows"], include_in_schema=False)

_FORM = "partials/panels/maintenance/window_form_panel.html"
_SAVED: dict[str, Any] = {"closeSidePanel": {}, "refreshPage": {}}


@router.get(
    "/maintenance-windows",
    response_class=HTMLResponse,
    name="maintenance_windows.index",
)
async def maintenance_windows_page(
    request: Request,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: PerPageFilter = None,
    state: MaintenanceStateFilter = None,
) -> HTMLResponse:
    """The windows: open, to come, over."""
    enrich_span_from_user(current_user)
    context = await MaintenanceWindowsViewService.build_list_context(
        db, request, current_user, page=page, per_page=per_page, state=state
    )
    return templates.TemplateResponse(
        request, "pages/maintenance_windows.html", context
    )


@router.get(
    "/maintenance-windows/new",
    response_class=HTMLResponse,
    name="maintenance_windows.new",
)
async def new_maintenance_window(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    context = await MaintenanceWindowsViewService.build_new_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/maintenance-windows",
    response_class=HTMLResponse,
    name="maintenance_windows.create",
)
async def create_maintenance_window(
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[MaintenanceWindowFields, Depends()],
) -> Response:
    """Make a window."""
    enrich_span_from_user(current_user)
    said = await MaintenanceWindowsViewService.create(
        db, current_user, fields.as_dict()
    )
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.get(
    "/maintenance-windows/{window_id}/edit",
    response_class=HTMLResponse,
    name="maintenance_windows.edit",
)
async def edit_maintenance_window(
    request: Request,
    window_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one window."""
    enrich_span_from_user(current_user)
    context = await MaintenanceWindowsViewService.build_edit_context(
        db, request, current_user, window_id
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/maintenance-windows/{window_id}",
    response_class=HTMLResponse,
    name="maintenance_windows.update",
)
async def update_maintenance_window(
    window_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[MaintenanceWindowFields, Depends()],
    version: Annotated[datetime, Form()],
) -> Response:
    """Save the form."""
    enrich_span_from_user(current_user)
    said = await MaintenanceWindowsViewService.update(
        db, current_user, window_id, fields.as_dict(), version
    )
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.post(
    "/maintenance-windows/{window_id}/end",
    response_class=HTMLResponse,
    name="maintenance_windows.end",
)
async def end_maintenance_window(
    window_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Close an open window now."""
    enrich_span_from_user(current_user)
    said = await MaintenanceWindowsViewService.end(db, current_user, window_id)
    return hx_empty_with_toast(said, extra_events={"refreshPage": {}})


@router.delete(
    "/maintenance-windows/{window_id}",
    response_class=HTMLResponse,
    name="maintenance_windows.delete",
)
async def delete_maintenance_window(
    window_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete a window."""
    enrich_span_from_user(current_user)
    await MaintenanceWindowsViewService.delete(db, current_user, window_id)
    return hx_empty_with_toast("Window deleted")
