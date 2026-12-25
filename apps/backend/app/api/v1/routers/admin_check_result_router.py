"""
Admin API check result router - a check's results, history and summary.

Every route reads, so any API token may call it; a viewer's reads are masked
by the core service.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import (
    MaxPointsFilter,
    SinceFilter,
    SuccessFilter,
    UntilFilter,
)
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.db import get_db
from app.schemas.admin_check_result_schema import (
    AdminCheckResultDetail,
    CheckHistory,
    CheckResultPage,
    CheckSummary,
)
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.services.core.admin_check_result_core_service import (
    MAX_HOURS,
    AdminCheckResultCoreService,
)

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/checks",
    tags=["Admin API: Check results"],
    dependencies=[Depends(require_scope("checks"))],
)

LIMIT = settings.security.admin_api_rate_limit

# How far back a history or summary reads: an hour to 30 days.
Hours = Annotated[int, Query(ge=1, le=MAX_HOURS)]


@router.get(
    "/{check_id}/results",
    response_model=DataResponse[CheckResultPage],
    name="api.admin.check_results.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_check_results(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    since: SinceFilter = None,
    until: UntilFilter = None,
    success: SuccessFilter = None,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DataResponse[CheckResultPage]:
    """One page of the check's results, newest first: the last 24 hours unless
    `since`/`until` say otherwise (at most 31 days). `success=false` keeps the
    failed ones alone."""
    return DataResponse(
        data=await AdminCheckResultCoreService.list_results(
            db,
            principal.user.role,
            check_id,
            since=since,
            until=until,
            success=success,
            page=page,
            per_page=per_page,
        )
    )


@router.get(
    "/{check_id}/results/{result_id}",
    response_model=DataResponse[AdminCheckResultDetail],
    name="api.admin.check_results.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_check_result(
    request: Request,
    check_id: UUID,
    result_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AdminCheckResultDetail]:
    """One result of the check, whole, with its artifacts' metadata."""
    return DataResponse(
        data=await AdminCheckResultCoreService.get_result(
            db, principal.user.role, check_id, result_id
        )
    )


@router.get(
    "/{check_id}/history",
    response_model=DataResponse[CheckHistory],
    name="api.admin.check_history.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_check_history(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Hours = 24,
    since: SinceFilter = None,
    max_points: MaxPointsFilter = None,
) -> DataResponse[CheckHistory]:
    """The check's results over the last `hours`, in time buckets. `since`, at most
    30 days ago, takes the place of `hours`."""
    return DataResponse(
        data=await AdminCheckResultCoreService.history(
            db,
            principal.user.role,
            check_id,
            hours,
            since=since,
            max_points=max_points,
        )
    )


@router.get(
    "/{check_id}/summary",
    response_model=DataResponse[CheckSummary],
    name="api.admin.check_summary.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_check_summary(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Hours = 24,
    since: SinceFilter = None,
) -> DataResponse[CheckSummary]:
    """Counts, uptime and latency over the last `hours`, and the latest result.
    `since`, at most 30 days ago, takes the place of `hours`."""
    return DataResponse(
        data=await AdminCheckResultCoreService.summary(
            db, principal.user.role, check_id, hours, since=since
        )
    )
