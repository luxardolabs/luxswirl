"""
Check router - web UI for check details.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.query_params import HistoryHoursFilter, RunFilter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.check_detail_view_service import CheckDetailViewService
from app.shared.logger import get_logger
from app.web.deps import CurrentUserWeb
from app.web.templates import templates

logger = get_logger("luxswirl.web.routers.check")

router = APIRouter(tags=["Web UI - Checks"])


@router.get(
    "/check/{check_id}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.show",
)
async def check_detail_panel(
    request: Request,
    check_id: Annotated[UUID, Path(description="Check UUID")],
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: HistoryHoursFilter = None,
    result_id: RunFilter = None,
) -> HTMLResponse:
    """
    Check detail panel for split-screen layout - opened when clicking a check row on dashboard.
    A synthetic check's panel shows the run `result_id` names, one of its own.

    A page without a split screen (outages, alerting, notification logs) asks for it
    into the slide-over's container, and gets it in a slide-over that closes.
    """
    enrich_span_from_user(current_user)
    if hours is None:
        hours = await CheckDetailViewService.resolve_default_chart_hours(db)

    detail = await CheckDetailViewService.get_check_detail(
        db, request, check_id, current_user.role, hours=hours, result_id=result_id
    )

    if not detail:
        return templates.TemplateResponse(
            request,
            "partials/error.html",
            {
                "current_user": current_user,
                "error": f"Check {check_id} not found",
            },
            status_code=404,
        )

    slides_over = request.headers.get("HX-Target") == "panel-container"
    return templates.TemplateResponse(
        request,
        "partials/panels/checks/check_detail_slide_over.html"
        if slides_over
        else "partials/panels/checks/check_detail_panel.html",
        # The whole view-model, never its keys listed here: one left out is a part
        # of the panel that silently does not render.
        {"current_user": current_user, "check_id": check_id, **detail},
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/checks/detail/empty",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="checks.detail_empty",
)
async def check_detail_empty(
    request: Request,
    current_user: CurrentUserWeb,
) -> HTMLResponse:
    """
    Return empty state for check detail panel.

    Used when deleting a check to restore the default empty state.
    """
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/checks/check_detail_empty.html",
        {
            "current_user": current_user,
        },
    )
