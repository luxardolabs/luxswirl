"""
Database Health router — admin monitoring & metrics for the database.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import StatementStatsUnavailableException
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.models.enum_model import StatementSort
from app.services.views.database_health_view_service import DatabaseHealthViewService
from app.shared.logger import get_logger
from app.web.deps import AdminUserWeb
from app.web.hx_responses import hx_toast_trigger, hx_toast_without_swap
from app.web.templates import templates

logger = get_logger("luxswirl.web.database_health")

router = APIRouter(tags=["Web UI - Database Health"], include_in_schema=False)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/database-health", response_class=HTMLResponse, name="database_health.index"
)
async def database_health_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: AdminUserWeb,
) -> HTMLResponse:
    """Database health page — comprehensive database metrics and monitoring."""
    enrich_span_from_user(current_user)
    context = await DatabaseHealthViewService.build_health_page_context(
        db, request, current_user
    )
    return templates.TemplateResponse(
        request, "pages/settings/database_health.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/database-health/refresh",
    response_class=HTMLResponse,
    name="database_health.refresh",
)
async def database_health_refresh(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: AdminUserWeb,
) -> HTMLResponse:
    """HTMX endpoint — refresh database health metrics."""
    enrich_span_from_user(current_user)
    context = await DatabaseHealthViewService.build_health_refresh_context(
        db, request, current_user
    )
    return templates.TemplateResponse(
        request, "partials/settings/database_health.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/database-health/chart-data",
    response_class=HTMLResponse,
    name="database_health.chart_data",
)
async def database_growth_chart_data(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: AdminUserWeb,
    hours: Annotated[
        int, Query(ge=1, le=8760, description="Hours of data to fetch")
    ] = 168,
) -> HTMLResponse:
    """The growth chart's data fragment, fetched by the page's chart script."""
    enrich_span_from_user(current_user)
    context = await DatabaseHealthViewService.build_growth_chart_context(
        db, request, hours
    )
    return templates.TemplateResponse(
        request, "partials/settings/database_growth_data.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/database-health/statements",
    response_class=HTMLResponse,
    name="database_health.statements",
)
async def slowest_statements(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: AdminUserWeb,
    sort: Annotated[StatementSort, Query()] = StatementSort.TOTAL,
) -> HTMLResponse:
    """The slowest statements, which the page fetches on its own."""
    enrich_span_from_user(current_user)
    context = await DatabaseHealthViewService.build_statements_context(
        db, request, sort
    )
    return templates.TemplateResponse(
        request, "partials/settings/database_statements.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/database-health/statements/reset",
    response_class=HTMLResponse,
    name="database_health.statements_reset",
)
async def reset_slowest_statements(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: AdminUserWeb,
    sort: Annotated[StatementSort, Query()] = StatementSort.TOTAL,
) -> Response:
    """Start the statements' figures afresh. Returns the fragment."""
    enrich_span_from_user(current_user)
    try:
        context = await DatabaseHealthViewService.reset_statements(
            db, request, sort, current_user
        )
    except StatementStatsUnavailableException as e:
        return hx_toast_without_swap(e.message)
    response = templates.TemplateResponse(
        request, "partials/settings/database_statements.html", context
    )
    response.headers["HX-Trigger"] = hx_toast_trigger(
        "Statement figures started afresh"
    )
    return response
