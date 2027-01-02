"""
Checks router — web UI for managing health checks.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BeforeValidator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CheckNotFoundException
from app.core.query_params import (
    CheckTypeFilter,
    SearchFilter,
    TagFilter,
    empty_to_none,
)
from app.core.rate_limit import (
    BULK_PREVIEW_RATE_LIMIT,
    limiter,
    web_session_rate_limit_key,
)
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.check_bulk_form_schema import BulkActionForm, BulkModifyForm
from app.services.views.check_dependents_view_service import (
    CheckDependentsViewService,
)
from app.services.views.check_run_view_service import CheckRunViewService
from app.services.views.checks_view_service import ChecksViewService
from app.services.views.status_view_service import StatusViewService
from app.shared.logger import get_logger
from app.web.check_form import (
    CheckCloneFields,
    CheckCreateFields,
    CheckUpdateFields,
)
from app.web.deps import EditorUserWeb
from app.web.hx_responses import hx_empty_with_toast
from app.web.render import bulk_oob_response, error_partial, job_status_oob_response
from app.web.templates import templates

logger = get_logger("luxswirl.web.routers.checks")

router = APIRouter(tags=["Web UI - Checks"])

# ---- HTMX selectors / forms ---------------------------------------------


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/checks/assignment-mode-selector",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.assignment_mode_selector",
)
async def assignment_mode_selector(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    assignment_mode: Annotated[str, Query()] = "manual",
    check_id: Annotated[
        UUID | None,
        BeforeValidator(empty_to_none),
        Query(description="The check edited or cloned"),
    ] = None,
) -> Response:
    """Return assignment selector UI based on mode."""
    enrich_span_from_user(current_user)
    try:
        context = await ChecksViewService.build_assignment_mode_selector_context(
            db, request, current_user, assignment_mode, check_id
        )
    except CheckNotFoundException as e:
        return error_partial(request, current_user, str(e), 404)
    if context is None:
        return HTMLResponse(content="")
    return templates.TemplateResponse(
        request, "partials/check_assignment_selector.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/checks/retry-room",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.retry_room",
)
async def retry_room(
    request: Request,
    current_user: EditorUserWeb,
    interval: Annotated[str, Query()] = "",
    timeout_seconds: Annotated[str, Query()] = "",
    retry_attempts: Annotated[str, Query()] = "",
    retry_interval_seconds: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """How many retries the values in the check form leave room for."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/checks/retry_room.html",
        ChecksViewService.build_retry_room_context(
            request,
            current_user,
            interval=interval,
            timeout_seconds=timeout_seconds,
            retry_attempts=retry_attempts,
            retry_interval_seconds=retry_interval_seconds,
        ),
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/checks/create-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.new",
)
async def create_form(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
) -> HTMLResponse:
    """Get the create form for a new check."""
    enrich_span_from_user(current_user)
    context = await ChecksViewService.build_create_form_context(
        db, request, current_user
    )
    return templates.TemplateResponse(
        request, "partials/panels/checks/check_form_panel.html", context
    )


@router.get(
    "/checks/{check_id}/edit-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.edit",
)
async def edit_form(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Get the edit form for an existing check."""
    enrich_span_from_user(current_user)
    try:
        context = await ChecksViewService.build_edit_form_context(
            db, request, current_user, check_id
        )
        return templates.TemplateResponse(
            request, "partials/panels/checks/check_form_panel.html", context
        )
    except CheckNotFoundException as e:
        logger.exception("Check not found")
        return error_partial(request, current_user, str(e), 404)


@router.get(
    "/checks/{check_id}/clone-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.clone_form",
)
async def clone_form(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID to clone")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Get the clone form for an existing check."""
    enrich_span_from_user(current_user)
    try:
        context = await ChecksViewService.build_clone_form_context(
            db, request, current_user, check_id
        )
        return templates.TemplateResponse(
            request, "partials/panels/checks/check_form_panel.html", context
        )
    except CheckNotFoundException as e:
        logger.exception("Check not found")
        return error_partial(request, current_user, str(e), 404)


# ---- Mutations ----------------------------------------------------------


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/{check_id}/clone",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.clone",
)
async def clone_check_handler(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID to clone")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[CheckCloneFields, Depends()],
) -> Response:
    """Create a clone of an existing check."""
    enrich_span_from_user(current_user)
    return await ChecksViewService.handle_clone_check_form(
        db, request, check_id, current_user, fields.as_dict()
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/create",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.create",
)
async def create_check_assignment(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    fields: Annotated[CheckCreateFields, Depends()],
) -> Response:
    """Create a new check (or bulk import if check_type is http-bulk)."""
    enrich_span_from_user(current_user)
    return await ChecksViewService.handle_create_check_form(
        db, request, current_user, fields.as_dict()
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/test",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.test",
)
async def test_check(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    fields: Annotated[CheckCreateFields, Depends()],
    source_id: Annotated[
        UUID | None,
        BeforeValidator(empty_to_none),
        Query(description="The check a clone's form shows"),
    ] = None,
) -> Response:
    """Try the form's check on its agent, saving nothing."""
    enrich_span_from_user(current_user)
    return await CheckRunViewService.try_form(
        db, request, current_user, fields.as_dict(), shown_id=source_id
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/{check_id}/test",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.test_edit",
)
async def test_check_edit(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    fields: Annotated[CheckUpdateFields, Depends()],
) -> Response:
    """Try an edit on the check's agent, saving nothing."""
    enrich_span_from_user(current_user)
    return await CheckRunViewService.try_form(
        db, request, current_user, fields.as_dict(), shown_id=check_id
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/{check_id}/run",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.run",
)
async def run_check_now(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    agent_id: Annotated[
        UUID | None, Form(description="The agent, when several run it")
    ] = None,
) -> Response:
    """Run a saved check now, or offer its agents when several run it."""
    enrich_span_from_user(current_user)
    return await CheckRunViewService.run_now(
        db, request, current_user, check_id, agent_id
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/checks/runs/{run_id}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.run_status",
)
async def check_run_status(
    request: Request,
    run_id: Annotated[UUID, Path(description="Check run UUID")],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
) -> Response:
    """A run asked for, as it stands: polled while it is open."""
    enrich_span_from_user(current_user)
    return await CheckRunViewService.status(db, request, current_user, run_id)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/{check_id}/update",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.update",
)
async def update_check(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[CheckUpdateFields, Depends()],
) -> Response:
    """Update an existing check."""
    enrich_span_from_user(current_user)
    return await ChecksViewService.handle_update_check_form(
        db, request, check_id, current_user, fields.as_dict()
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/{check_id}/toggle",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.toggle",
)
async def toggle_check(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Toggle check enabled/disabled status."""
    enrich_span_from_user(current_user)
    context = await ChecksViewService.toggle_check_handler(
        db, request, check_id, current_user
    )
    return templates.TemplateResponse(
        request, "partials/checks/toggle_button.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.delete(
    "/checks/{check_id}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.delete",
)
async def delete_check(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete a check: enqueues a maintenance job that runs the cascade."""
    enrich_span_from_user(current_user)
    return await ChecksViewService.enqueue_check_delete(
        db, request, current_user, check_id
    )


# ---- Dependents management ----------------------------------------------


@router.get(
    "/checks/{check_id}/dependents",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="check_dependents.index",
)
async def dependents_panel(
    request: Request,
    check_id: Annotated[UUID, Path(description="Parent check UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    check_type: CheckTypeFilter = None,
    agent_name: SearchFilter = None,
    tags: TagFilter = None,
    search: SearchFilter = None,
) -> Response:
    """Side-panel: manage which checks depend on this one."""
    enrich_span_from_user(current_user)
    try:
        context = await CheckDependentsViewService.build_panel_context(
            db,
            request,
            current_user,
            check_id,
            check_type=check_type,
            agent_name=agent_name,
            tags=tags,
            search=search,
        )
        return templates.TemplateResponse(
            request, "partials/panels/checks/dependents_panel.html", context
        )
    except CheckNotFoundException as e:
        return error_partial(request, current_user, str(e), 404)


@router.post(
    "/checks/{check_id}/dependents",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="check_dependents.update",
)
async def update_dependents(
    request: Request,
    check_id: Annotated[UUID, Path(description="Parent check UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    dependent_ids: Annotated[list[str], Form(default_factory=list)],
    shown_dependent_ids: Annotated[list[UUID], Form(default_factory=list)],
) -> HTMLResponse:
    """Save the panel: the ticked checks attached, and of the dependents it listed
    those unticked detached. One its filters hid stays."""
    enrich_span_from_user(current_user)
    added, removed = await CheckDependentsViewService.set_dependents(
        db, check_id, dependent_ids, shown_dependent_ids, current_user
    )
    msg = f"Updated dependents: +{added} −{removed}"
    return hx_empty_with_toast(
        msg, extra_events={"closeSidePanel": {}, "refreshPage": {}}
    )


# ---- Bulk operations ----------------------------------------------------


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/bulk-action",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.bulk_action",
)
async def bulk_action(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    form: Annotated[BulkActionForm, Form()],
) -> HTMLResponse:
    """Perform bulk action on checks (delete, disable, enable).

    `action=delete` enqueues a maintenance job (cascade through check_results
    runs in the worker, not the web request). Other actions
    stay synchronous — they're in-place UPDATEs, no cascade.
    """
    enrich_span_from_user(current_user)
    # Background-friendly cases (cascade or large N) → enqueue maintenance
    # job; UI polls /maintenance/{id}/status via OOB swap into the slot.
    if form.action == "delete" or form.select_all:
        job, msg = await ChecksViewService.enqueue_bulk_check_action(
            db, form, current_user
        )
        return job_status_oob_response(request, current_user, job, msg)

    # Small N enable/disable: stay synchronous.
    message, toast_kind = await ChecksViewService.execute_bulk_action(
        db, form, current_user
    )
    oob_context = await StatusViewService.build_oob_status_context(
        db, request, current_user, form
    )
    return bulk_oob_response(oob_context, message, toast_kind)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/bulk-delete-impact",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.bulk_delete_impact",
)
async def bulk_delete_impact(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    form: Annotated[BulkActionForm, Form()],
) -> HTMLResponse:
    """What a delete of the selection does, asked for by its first click. A POST, as
    the selection can be too long for an address; it changes nothing."""
    enrich_span_from_user(current_user)
    context = await ChecksViewService.build_bulk_delete_impact_context(
        db, request, form, current_user
    )
    return templates.TemplateResponse(
        request, "partials/checks/bulk_delete_impact.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/bulk-modify",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.bulk_modify",
)
async def bulk_modify(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    form: Annotated[BulkModifyForm, Form()],
) -> HTMLResponse:
    """Enqueue a bulk_check_modify maintenance job."""
    enrich_span_from_user(current_user)
    job, count = await ChecksViewService.enqueue_bulk_modify(db, form, current_user)
    return job_status_oob_response(
        request, current_user, job, f"Modifying {count} check(s) in background…"
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/checks/bulk-preview",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.bulk_preview",
)
@limiter.limit(BULK_PREVIEW_RATE_LIMIT, key_func=web_session_rate_limit_key)
async def bulk_check_preview(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: EditorUserWeb,
    bulk_urls: Annotated[str, Form()] = "",
) -> HTMLResponse:
    """Generate preview of bulk check names from URLs and validate them."""
    enrich_span_from_user(current_user)
    context = await ChecksViewService.build_bulk_preview_context(
        db, request, current_user, bulk_urls
    )
    if context is None:
        return HTMLResponse(content="", status_code=200)
    return templates.TemplateResponse(request, "partials/bulk_preview.html", context)
