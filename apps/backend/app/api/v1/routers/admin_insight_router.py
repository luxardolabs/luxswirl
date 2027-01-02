"""
Admin API insight router - answers that read across checks, agents and alerts.

Every route only reads, so any API token may call one whose scopes grant each family
it reads; a viewer's reads are masked by the core services.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiUser, ScopedUptimeReport, require_scope, require_scopes
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import AgentIdFilter
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.failed_result_schema import FailedResults, FailedResultsQuery
from app.schemas.insight_schema import (
    MAX_HOURS,
    MAX_OUTAGES,
    ExplainedAlerts,
    FleetHealth,
    WhatHappened,
)
from app.schemas.recurring_outage_schema import (
    RecurringOutages,
    RecurringOutagesQuery,
)
from app.schemas.scan_coverage_schema import ParentSuggestions
from app.schemas.uptime_report_schema import UptimeReport
from app.services.core.failed_result_core_service import FailedResultCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.parent_suggestion_core_service import (
    ParentSuggestionCoreService,
)
from app.services.core.recurring_outage_core_service import RecurringOutageCoreService
from app.services.core.uptime_report_core_service import UptimeReportCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/checks",
    tags=["Admin API: Insights"],
    dependencies=[Depends(require_scope("checks"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "/outages",
    response_model=DataResponse[WhatHappened],
    name="api.admin.insights.outages",
    dependencies=[Depends(require_scopes("notifications:read"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_what_happened(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Annotated[int, Query(ge=1, le=MAX_HOURS)] = 24,
    limit: Annotated[int, Query(ge=1, le=MAX_OUTAGES)] = 50,
) -> DataResponse[WhatHappened]:
    """The outages of the last `hours`, newest first: when each began, how long it
    lasted, whether it is over, and what alerts sent about it."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await InsightCoreService.what_happened(
            db,
            principal.user.role,
            hours,
            limit=limit,
            reads_agents=principal.may_read_agents,
        )
    )


@router.get(
    "/recurring-outages",
    response_model=DataResponse[RecurringOutages],
    name="api.admin.insights.recurring_outages",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_recurring_outages(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    asked: Annotated[RecurringOutagesQuery, Query()],
) -> DataResponse[RecurringOutages]:
    """The checks whose outages repeat on a schedule: the period, the times they begin,
    and how long they usually last."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await RecurringOutageCoreService.find(db, asked))


@router.get(
    "/failed-results",
    response_model=DataResponse[FailedResults],
    name="api.admin.insights.failed_results",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_search_failed_results(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    asked: Annotated[FailedResultsQuery, Query()],
) -> DataResponse[FailedResults]:
    """The failed results of every check that match an error's text, its kind or
    category, or an HTTP status, by check: how many, the first and the last."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await FailedResultCoreService.search(db, principal.user.role, asked)
    )


@router.get(
    "/uptime-report",
    response_model=DataResponse[UptimeReport],
    name="api.admin.insights.uptime_report",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_uptime_report(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    asked: ScopedUptimeReport,
) -> DataResponse[UptimeReport]:
    """Uptime, outages, downtime and the worst checks of each tag, status page or check
    over 7, 30 or 90 days, the lowest uptime first."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await UptimeReportCoreService.report(db, asked))


@router.get(
    "/fleet-health",
    response_model=DataResponse[FleetHealth],
    name="api.admin.insights.fleet_health",
    dependencies=[Depends(require_scopes("agents:read"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_fleet_health(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[FleetHealth]:
    """What needs a look now: the checks down, flapping, slower than usual or silent,
    the agents in trouble, and what is wrong with LuxSwirl itself."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await InsightCoreService.fleet_health(
            db, reads_notifications=principal.may_read_notifications
        )
    )


@router.get(
    "/suggested-parents",
    response_model=DataResponse[ParentSuggestions],
    name="api.admin.insights.suggested_parents",
    dependencies=[Depends(require_scopes("jobs:read"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_suggest_check_parents(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    agent_id: AgentIdFilter = None,
) -> DataResponse[ParentSuggestions]:
    """The checks to have depend on their machine's ping check, and the dependents
    whose parent pings another machine. Nothing is changed."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await ParentSuggestionCoreService.suggest(db, agent_id=agent_id)
    )


@router.get(
    "/{check_id}/alerts",
    response_model=DataResponse[ExplainedAlerts],
    name="api.admin.insights.explain_alerts",
    dependencies=[Depends(require_scopes("alerts:read", "notifications:read"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_explain_alerts(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[ExplainedAlerts]:
    """The alerts that cover the check, what holds each back now, who it would tell,
    and how its last notification went."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await InsightCoreService.explain_alerts(db, principal.user.role, check_id)
    )
