"""
Admin API job router - agent jobs (network scan and discover), by id.

Reads take any API token; creating, cancelling and deleting a job, and
creating checks from a scan, take an editor's or an admin's, as on the web
jobs page.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope, require_scopes
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import (
    AgentIdFilter,
    JobStatusFilter,
    JobTypeFilter,
    TagFilter,
)
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_job_schema import (
    AdminJobChecks,
    AdminJobCreate,
    JobChecksCreated,
    JobPage,
    JobTypeInfo,
)
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.schemas.job_schema import JobResponse
from app.schemas.scan_coverage_schema import MAX_LISTED, ScanCoverage
from app.services.core.admin_job_core_service import AdminJobCoreService
from app.services.core.scan_coverage_core_service import ScanCoverageCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/jobs",
    tags=["Admin API: Jobs"],
    dependencies=[Depends(require_scope("jobs"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get("", response_model=DataResponse[JobPage], name="api.admin.jobs.index")
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_agent_jobs(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    status: JobStatusFilter = None,
    job_type: JobTypeFilter = None,
    agent_id: AgentIdFilter = None,
    tag: TagFilter = None,
    include_result: Annotated[
        bool, Query(description="Whether each job carries its `result`; null when not")
    ] = True,
) -> DataResponse[JobPage]:
    """One page of jobs, highest priority first, then newest."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminJobCoreService.list_jobs(
            db,
            principal.user.role,
            page=page,
            per_page=per_page,
            status=status,
            job_type=job_type,
            agent_id=agent_id,
            tag=tag,
            include_result=include_result,
        )
    )


@router.get(
    "/types",
    response_model=DataResponse[list[JobTypeInfo]],
    name="api.admin.job_types.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_job_types(
    request: Request, principal: ApiUser
) -> DataResponse[list[JobTypeInfo]]:
    """Every job type, with the JSON Schema of the params it takes."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=AdminJobCoreService.job_types())


@router.post(
    "",
    response_model=DataResponse[JobResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.jobs.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_agent_job(
    request: Request,
    data: AdminJobCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[JobResponse]:
    """Queue a job; its agent picks it up on its next heartbeat."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminJobCoreService.create_job(db, principal.user.username, data)
    )


@router.get(
    "/{job_id}", response_model=DataResponse[JobResponse], name="api.admin.jobs.show"
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_agent_job(
    request: Request,
    job_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[JobResponse]:
    """One job, with its result once it has finished."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminJobCoreService.get_job(db, principal.user.role, job_id)
    )


@router.get(
    "/{job_id}/coverage",
    response_model=DataResponse[ScanCoverage],
    name="api.admin.job_coverage.show",
    dependencies=[Depends(require_scopes("checks:read"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_scan_coverage(
    request: Request,
    job_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    limit: Annotated[
        int, Query(ge=1, le=MAX_LISTED, description="The most hosts to list")
    ] = MAX_LISTED,
) -> DataResponse[ScanCoverage]:
    """The hosts and open ports a completed network scan found that no check of its
    agent watches."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await ScanCoverageCoreService.coverage(
            db, principal.user.role, job_id, limit=limit
        )
    )


@router.post(
    "/{job_id}/cancel",
    response_model=DataResponse[JobResponse],
    name="api.admin.jobs.cancel",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_cancel_agent_job(
    request: Request,
    job_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[JobResponse]:
    """Cancel a job that has not finished; a finished one is a 409."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminJobCoreService.cancel_job(db, job_id))


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.jobs.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_agent_job(
    request: Request,
    job_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    enrich_span_from_user(principal.user)
    await AdminJobCoreService.delete_job(db, job_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{job_id}/checks",
    response_model=DataResponse[JobChecksCreated],
    # `checks` and `dry_run` are said only when a template or a dry run asked for them.
    response_model_exclude_unset=True,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {
            "model": DataResponse[JobChecksCreated],
            "description": "With `dry_run`: the checks it would make. None was made",
        }
    },
    name="api.admin.job_checks.create",
    dependencies=[Depends(require_scopes("checks:write"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_checks_from_job(
    request: Request,
    response: Response,
    job_id: UUID,
    data: AdminJobChecks,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[JobChecksCreated]:
    """Create checks from a scan's hosts, one kind of them or by a template that says
    which host and port gets which; one that exists is skipped."""
    enrich_span_from_user(principal.user)
    if data.dry_run:
        response.status_code = status.HTTP_200_OK
    return DataResponse(data=await AdminJobCoreService.create_checks(db, job_id, data))
