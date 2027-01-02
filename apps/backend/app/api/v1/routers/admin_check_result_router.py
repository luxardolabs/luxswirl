"""
Admin API check result router - a check's results, history and summary.

Every route reads, so any API token may call it; a viewer's reads are masked
by the core service. An artifact's bytes cannot be, so they are an editor's.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope
from app.core.config import settings
from app.core.content_disposition import content_disposition
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import (
    MaxPointsFilter,
    SinceFilter,
    SuccessFilter,
    UntilFilter,
)
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.models.enum_model import ArtifactContentType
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
    enrich_span_from_user(principal.user)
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
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckResultCoreService.get_result(
            db, principal.user.role, check_id, result_id
        )
    )


@router.get(
    "/{check_id}/results/{result_id}/artifacts/{artifact_id}",
    response_class=Response,
    responses={
        200: {
            "description": "The artifact itself, of the type its metadata names",
            "content": {
                kind.value: {"schema": {"type": "string", "format": "binary"}}
                for kind in ArtifactContentType
            },
        }
    },
    name="api.admin.check_result_artifacts.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_check_artifact(
    request: Request,
    check_id: UUID,
    result_id: UUID,
    artifact_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """A result's screenshot (`image/png`) or Playwright trace (`application/zip`),
    itself and not in the envelope, for an editor or admin. It is read only through
    the result's own check."""
    enrich_span_from_user(principal.user)
    artifact = await AdminCheckResultCoreService.get_artifact(
        db, check_id, result_id, artifact_id
    )
    shown = artifact.content_type == ArtifactContentType.PNG
    return Response(
        content=artifact.data,
        media_type=artifact.content_type,
        headers={
            "Content-Disposition": content_disposition(
                "inline" if shown else "attachment", artifact.filename
            ),
            "Cache-Control": "private, no-store",
        },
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
    enrich_span_from_user(principal.user)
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
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckResultCoreService.summary(
            db, principal.user.role, check_id, hours, since=since
        )
    )
