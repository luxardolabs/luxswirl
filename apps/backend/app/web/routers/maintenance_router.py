"""Maintenance jobs router — status polling partial for backend cascading mutations.

NOT to be confused with the user-facing Jobs page (`jobs_router`). These rows
are backend-internal intent rows; the only UI surface is the polling partial
returned by GET /maintenance/{id}/status, which whichever page enqueued the
job has embedded inline, and its Cancel button (POST /maintenance/{id}/cancel)
while the job is queued.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundException
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.maintenance_job_view_service import MaintenanceJobViewService
from app.shared.logger import get_logger
from app.web.deps import CurrentUserWeb, EditorUserWeb
from app.web.templates import templates

logger = get_logger("luxswirl.web.routers.maintenance")

router = APIRouter(tags=["Web UI - Maintenance"])


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/maintenance/{job_id}/status",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="maintenance_jobs.status",
)
async def maintenance_job_status(
    request: Request,
    job_id: Annotated[UUID, Path(description="Maintenance job UUID")],
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Render the polling partial. Returns 404 if the row was reaped."""
    enrich_span_from_user(current_user)
    try:
        context = await MaintenanceJobViewService.build_status_partial_context(
            db, request, current_user, job_id
        )
    except NotFoundException:
        return HTMLResponse("", status_code=404)

    return templates.TemplateResponse(
        request,
        "partials/maintenance/job_status.html",
        context,
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/maintenance/{job_id}/cancel",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="maintenance_jobs.cancel",
)
async def maintenance_job_cancel(
    request: Request,
    job_id: Annotated[UUID, Path(description="Maintenance job UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Cancel a queued job (its owner's, or any for an admin): the partial, failed as cancelled."""
    enrich_span_from_user(current_user)
    context = await MaintenanceJobViewService.cancel_and_build_status_context(
        db, request, current_user, job_id
    )
    return templates.TemplateResponse(
        request,
        "partials/maintenance/job_status.html",
        context,
    )
