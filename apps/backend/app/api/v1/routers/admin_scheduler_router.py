"""
Admin API scheduler router - the scheduled jobs, addressed by job key.

Every route takes an admin's token, as the web UI's scheduler page takes an
admin.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiAdmin, require_scope, what_let_the_admin_in
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import RowKey
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import Conditions, get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.scheduler_schema import (
    SchedulerExecutionResponse,
    SchedulerJobResponse,
    SchedulerRunResult,
)
from app.services.core.admin_scheduler_core_service import AdminSchedulerCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/scheduler/jobs",
    tags=["Admin API: Scheduler"],
    dependencies=[Depends(require_scope("scheduler", admin_writes=True))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "",
    response_model=DataResponse[list[SchedulerJobResponse]],
    name="api.admin.scheduler_jobs.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_jobs(
    request: Request, principal: ApiAdmin
) -> DataResponse[list[SchedulerJobResponse]]:
    """Every scheduled job, with its schedule and run statistics."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminSchedulerCoreService.list_jobs())


@router.get(
    "/{job_key}",
    response_model=DataResponse[SchedulerJobResponse],
    name="api.admin.scheduler_jobs.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_job(
    request: Request, job_key: RowKey, principal: ApiAdmin
) -> DataResponse[SchedulerJobResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminSchedulerCoreService.get_job(job_key))


@router.get(
    "/{job_key}/history",
    response_model=DataResponse[list[SchedulerExecutionResponse]],
    name="api.admin.scheduler_jobs.history",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_job_history(
    request: Request,
    job_key: RowKey,
    principal: ApiAdmin,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DataResponse[list[SchedulerExecutionResponse]]:
    """The job's newest runs, newest first."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminSchedulerCoreService.get_history(job_key, limit)
    )


@router.post(
    "/{job_key}/enable",
    response_model=DataResponse[SchedulerJobResponse],
    name="api.admin.scheduler_jobs.enable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_enable_job(
    request: Request,
    job_key: RowKey,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SchedulerJobResponse]:
    """Turn the job on; it is scheduled from now."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminSchedulerCoreService.set_enabled(db, job_key, True)
    )


@router.post(
    "/{job_key}/disable",
    response_model=DataResponse[SchedulerJobResponse],
    name="api.admin.scheduler_jobs.disable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_disable_job(
    request: Request,
    job_key: RowKey,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SchedulerJobResponse]:
    """Turn the job off; it runs again only when turned on or run by hand."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminSchedulerCoreService.set_enabled(db, job_key, False)
    )


@router.post(
    "/{job_key}/run",
    response_model=DataResponse[SchedulerRunResult],
    name="api.admin.scheduler_jobs.run",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_run_job(
    request: Request,
    job_key: RowKey,
    principal: ApiAdmin,
    let_in_by: Annotated[Conditions, Depends(what_let_the_admin_in)],
) -> DataResponse[SchedulerRunResult]:
    """Run the job now and answer when it ends; a failed run is a `200` whose
    `status` is `failed`, with its `error`."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminSchedulerCoreService.run_job(job_key, let_in_by=let_in_by)
    )


@router.post(
    "/{job_key}/reset",
    response_model=DataResponse[SchedulerJobResponse],
    name="api.admin.scheduler_jobs.reset",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_reset_job(
    request: Request,
    job_key: RowKey,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SchedulerJobResponse]:
    """Clear the job's retry count and failures, and turn it back on."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminSchedulerCoreService.reset_job(db, job_key))
