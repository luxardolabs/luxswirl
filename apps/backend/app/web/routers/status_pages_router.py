"""
Status Pages router — web UI for managing custom status pages/dashboards.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BeforeValidator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import StatusPageNotFoundException
from app.core.query_params import (
    AgentIdFilter,
    CheckTypeFilter,
    HealthStatusFilter,
    PerPageFilter,
    SearchFilter,
    TagsFilter,
    TimeRangeFilter,
    empty_to_none,
)
from app.core.rate_limit import limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.services.views.maintenance_job_view_service import MaintenanceJobViewService
from app.services.views.status_pages_view_service import StatusPagesViewService
from app.shared.logger import get_logger
from app.web.deps import (
    CurrentUserWeb,
    EditorUserWeb,
    OptionalUserWeb,
    drawn_page_is_current,
)
from app.web.hx_responses import hx_close_panel_and_refresh, hx_toast_trigger
from app.web.render import (
    error_page,
    error_partial,
    public_error_page,
    public_status_content,
)
from app.web.templates import templates

logger = get_logger("luxswirl.web.routers.status_pages")

router = APIRouter(tags=["Web UI - Status Pages"])


# ---- list / forms ---------------------------------------------------------


@router.get(
    "/status-pages",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.index",
)
async def status_pages_list(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: CurrentUserWeb,
    is_public: Annotated[
        str, Query(description="Filter by public/private status")
    ] = "all",
    page: Annotated[int, Query(ge=1, le=MAX_PAGE, description="Page number")] = 1,
    per_page: PerPageFilter = None,
) -> HTMLResponse:
    """Status pages list page — manage custom status dashboards."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.build_list_context(
        db, request, current_user, is_public, page, per_page
    )
    return templates.TemplateResponse(request, "pages/status_pages.html", context)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/status-pages/create-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.new",
)
async def create_form(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: CurrentUserWeb,
) -> HTMLResponse:
    """Get the create form for a new status page."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/status_page_form.html",
        await StatusPagesViewService.build_create_form_context(
            db, request, current_user
        ),
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/status-pages/{status_page_id}/edit-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.edit",
)
async def edit_form(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Get the edit form for an existing status page."""
    enrich_span_from_user(current_user)
    try:
        context = await StatusPagesViewService.build_edit_form_context(
            db, request, current_user, status_page_id
        )
        return templates.TemplateResponse(
            request, "partials/status_page_form.html", context
        )
    except StatusPageNotFoundException as e:
        logger.exception("Status page not found")
        return error_partial(request, current_user, str(e), 404)


# ---- create / update / delete --------------------------------------------


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/status-pages/create",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.create",
)
async def create_status_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    name: Annotated[str, Form()],
    slug: Annotated[str, Form()],
    description: Annotated[str, Form()] = "",
    is_public: Annotated[bool, Form()] = False,
    status_bar_minutes: Annotated[int, Form()] = 30,
    filter_agent_id: Annotated[
        UUID | None, BeforeValidator(empty_to_none), Form()
    ] = None,
    filter_tags: Annotated[str, Form()] = "",
) -> HTMLResponse:
    """Create a new status page."""
    enrich_span_from_user(current_user)
    await StatusPagesViewService.create_status_page(
        db,
        name,
        slug,
        description,
        is_public,
        status_bar_minutes,
        filter_agent_id,
        filter_tags,
    )
    return hx_close_panel_and_refresh()


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/status-pages/{status_page_id}/update",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.update",
)
async def update_status_page(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    name: Annotated[str, Form()],
    slug: Annotated[str, Form()],
    description: Annotated[str, Form()] = "",
    is_public: Annotated[bool, Form()] = False,
    status_bar_minutes: Annotated[int, Form()] = 30,
    filter_agent_id: Annotated[
        UUID | None, BeforeValidator(empty_to_none), Form()
    ] = None,
    filter_tags: Annotated[str, Form()] = "",
    filter_drawn: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    """Update an existing status page."""
    enrich_span_from_user(current_user)
    await StatusPagesViewService.update_status_page(
        db,
        status_page_id,
        name,
        slug,
        description,
        is_public,
        status_bar_minutes,
        filter_agent_id,
        filter_tags,
        filter_drawn,
    )
    return hx_close_panel_and_refresh()


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.delete(
    "/status-pages/{status_page_id}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.delete",
)
async def delete_status_page(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Enqueue a status_page_delete maintenance job; return the polling partial.

    Status pages cascade through dashboard_items. The cascade runs in the
    maintenance worker on its own session so this request commits in <100ms.
    """
    enrich_span_from_user(current_user)
    job = await StatusPagesViewService.enqueue_delete(
        db, status_page_id, owner_id=current_user.id
    )
    return templates.TemplateResponse(
        request,
        "partials/maintenance/job_status.html",
        MaintenanceJobViewService.build_status_context(request, current_user, job),
    )


# ---- manage page + dashboard ops -----------------------------------------


@router.get(
    "/status-pages/{status_page_id}/manage",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_pages.manage",
)
async def manage_status_page(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Management page for editing status page items (checks and groups)."""
    enrich_span_from_user(current_user)
    try:
        context = await StatusPagesViewService.build_manage_context(
            db, request, current_user, status_page_id
        )
        return templates.TemplateResponse(
            request, "pages/status_page_manage.html", context
        )
    except StatusPageNotFoundException as e:
        logger.exception("Status page not found")
        return error_page(request, current_user, str(e), 404)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/status-pages/{status_page_id}/available-checks",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_items.available_checks",
)
async def get_available_checks(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    agent_id: AgentIdFilter = None,
    check_type: CheckTypeFilter = None,
    status: HealthStatusFilter = None,
    tags: TagsFilter = None,
    search: SearchFilter = None,
) -> HTMLResponse:
    """Get filtered list of available checks for adding to dashboard."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.build_available_checks_context(
        db,
        request,
        current_user,
        status_page_id,
        agent_id,
        check_type,
        status,
        tags,
        search,
    )
    return templates.TemplateResponse(
        request, "partials/available_checks.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/status-pages/{status_page_id}/add-check",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_items.add_check",
)
async def add_check_to_dashboard(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    check_id: Annotated[UUID, Form()],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Add a check to the dashboard. Returns refreshed dashboard_items partial."""
    enrich_span_from_user(current_user)
    context, error = await StatusPagesViewService.add_check_to_dashboard(
        db, request, current_user, status_page_id, check_id
    )
    if error == "no_items":
        return HTMLResponse(content="", status_code=500)
    return templates.TemplateResponse(
        request,
        "partials/dashboard_items.html",
        context,
        headers={"HX-Trigger": hx_toast_trigger("Check added to dashboard")},
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.delete(
    "/status-pages/{status_page_id}/remove-item/{item_index}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_items.delete",
    dependencies=[Depends(drawn_page_is_current)],
)
async def remove_item_from_dashboard(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    item_index: Annotated[int, Path(description="Item index")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Remove an item from the dashboard."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.remove_item_from_dashboard(
        db, request, current_user, status_page_id, item_index
    )
    return templates.TemplateResponse(
        request,
        "partials/dashboard_items.html",
        context,
        headers={"HX-Trigger": hx_toast_trigger("Item removed from dashboard")},
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/status-pages/{status_page_id}/reorder",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_items.reorder",
    dependencies=[Depends(drawn_page_is_current)],
)
async def reorder_dashboard_items(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    items_json: Annotated[str, Form()],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Reorder items in the dashboard. Returns refreshed dashboard_items partial."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.reorder_dashboard_items(
        db, request, current_user, status_page_id, items_json
    )
    return templates.TemplateResponse(request, "partials/dashboard_items.html", context)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/status-pages/{status_page_id}/add-group",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_items.add_group",
)
async def add_group_to_dashboard(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    name: Annotated[str, Form()],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    filter_json: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    """Add a group to the dashboard. Returns refreshed dashboard_items partial."""
    enrich_span_from_user(current_user)
    context, error = await StatusPagesViewService.add_group_to_dashboard(
        db, request, current_user, status_page_id, name, filter_json
    )
    if error == "no_items":
        return HTMLResponse(content="", status_code=500)
    return templates.TemplateResponse(
        request,
        "partials/dashboard_items.html",
        context,
        headers={"HX-Trigger": hx_toast_trigger("Group added")},
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.patch(
    "/status-pages/{status_page_id}/rename-group/{item_index}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_groups.rename",
    dependencies=[Depends(drawn_page_is_current)],
)
async def rename_group_in_dashboard(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    item_index: Annotated[int, Path(description="Item index")],
    name: Annotated[str, Form()],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Rename a group. Returns refreshed dashboard_items partial."""
    enrich_span_from_user(current_user)
    if not name.strip():
        return HTMLResponse(content="", status_code=400)
    context = await StatusPagesViewService.rename_group(
        db, request, current_user, status_page_id, item_index, name.strip()
    )
    return templates.TemplateResponse(request, "partials/dashboard_items.html", context)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.patch(
    "/status-pages/{status_page_id}/update-group-filters/{item_index}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_groups.update_filters",
    dependencies=[Depends(drawn_page_is_current)],
)
async def update_group_filters_in_dashboard(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    item_index: Annotated[int, Path(description="Item index")],
    filter_json: Annotated[str, Form()],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Update filters for a dynamic filter group. Returns dashboard_items partial."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.update_group_filters(
        db, request, current_user, status_page_id, item_index, filter_json
    )
    return templates.TemplateResponse(request, "partials/dashboard_items.html", context)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.patch(
    "/status-pages/{status_page_id}/group/{item_index}/sort",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_groups.sort",
    dependencies=[Depends(drawn_page_is_current)],
)
async def update_group_sort_in_dashboard(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    item_index: Annotated[int, Path(description="Item index")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    sort_by: Annotated[str, Form()] = "manual",
    sort_direction: Annotated[str, Form()] = "asc",
) -> HTMLResponse:
    """Update sort settings for a group. Returns refreshed dashboard_items partial."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.update_group_sort(
        db, request, current_user, status_page_id, item_index, sort_by, sort_direction
    )
    return templates.TemplateResponse(request, "partials/dashboard_items.html", context)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/status-pages/{status_page_id}/dashboard-items",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="status_page_items.index",
)
async def get_dashboard_items(
    request: Request,
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Get dashboard items HTML (used for refreshing after filter changes)."""
    enrich_span_from_user(current_user)
    context = await StatusPagesViewService.build_dashboard_items_context(
        db, request, current_user, status_page_id
    )
    return templates.TemplateResponse(request, "partials/dashboard_items.html", context)


# ---- public view ----------------------------------------------------------


@router.get(
    "/status/{slug}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_status_pages.show",
)
@limiter.limit(settings.security.status_page_rate_limit)
async def view_public_status_page(
    request: Request,
    slug: Annotated[str, Path(description="Status page slug")],
    current_user: OptionalUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    time_range: TimeRangeFilter = None,
) -> Response:
    """Public view of a status page by slug at /status/{slug}."""
    enrich_span_from_user(current_user)
    try:
        context, signal = await StatusPagesViewService.build_public_view(
            db, request, current_user, slug, time_range, public_status_content
        )
        if signal == "redirect_login":
            return RedirectResponse(
                url=StatusPagesViewService.public_login_redirect_url(request, slug),
                status_code=307,
            )
        if signal == "not_found":
            return public_error_page(
                request,
                "This status page does not exist.",
                404,
                title="Status page not found",
            )
        return templates.TemplateResponse(
            request, "pages/status_page_public.html", context
        )
    except StatusPageNotFoundException:
        logger.warning("Status page not found", extra={"slug": slug})
        return public_error_page(
            request,
            "This status page does not exist.",
            404,
            title="Status page not found",
        )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/status/{slug}/partial",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_status_pages.partial",
)
@limiter.limit(settings.security.status_page_rate_limit)
async def view_public_status_page_partial(
    request: Request,
    slug: Annotated[str, Path(description="Status page slug")],
    current_user: OptionalUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    time_range: TimeRangeFilter = None,
) -> HTMLResponse:
    """Partial refresh endpoint for public status page (HTMX polling)."""
    enrich_span_from_user(current_user)
    content, status_code = await StatusPagesViewService.build_public_view_partial(
        db, request, current_user, slug, time_range, public_status_content
    )
    return HTMLResponse(content=content, status_code=status_code)
