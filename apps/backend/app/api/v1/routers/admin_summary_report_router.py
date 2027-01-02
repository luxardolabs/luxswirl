"""
Admin API summary report router - the weekly and monthly reports by email.

Reads take any API token, and what a report says is a viewer's to read; every change,
and sending one, takes an editor's.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope, require_scopes
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.summary_report_schema import (
    SummaryReportCreate,
    SummaryReportList,
    SummaryReportRead,
    SummaryReportResponse,
    SummaryReportSendResponse,
    SummaryReportText,
    SummaryReportUpdate,
)
from app.services.core.summary_report_core_service import SummaryReportCoreService
from app.services.core.summary_report_send_core_service import (
    SummaryReportSendCoreService,
)

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/summary-reports",
    tags=["Admin API: Summary reports"],
    dependencies=[Depends(require_scope("alerts"))],
)

LIMIT = settings.security.admin_api_rate_limit
# What a report says names every check it is about.
READS_CHECKS = [Depends(require_scopes("checks:read"))]


@router.get(
    "",
    response_model=DataResponse[SummaryReportList],
    name="api.admin.summary_reports.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_summary_reports(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportList]:
    """Every report, by name: when each is next due, and how the last one went."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await SummaryReportCoreService.list_reports(db))


@router.get(
    "/{report_id}",
    response_model=DataResponse[SummaryReportResponse],
    name="api.admin.summary_reports.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_summary_report(
    request: Request,
    report_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(data=await SummaryReportCoreService.get_report(db, report_id))


@router.get(
    "/{report_id}/preview",
    response_model=DataResponse[SummaryReportText],
    name="api.admin.summary_reports.preview",
    dependencies=READS_CHECKS,
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_preview_summary_report(
    request: Request,
    report_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportText]:
    """What the report would say now, whether it is on or not. Nothing is sent."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await SummaryReportSendCoreService.preview(db, report_id))


@router.get(
    "/{report_id}/last",
    response_model=DataResponse[SummaryReportRead],
    name="api.admin.summary_reports.last",
    dependencies=READS_CHECKS,
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_last_summary_report(
    request: Request,
    report_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportRead]:
    """The last one made, by itself or by hand: what it said, and whether it arrived
    (404 when none was made yet)."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await SummaryReportSendCoreService.last(db, report_id))


@router.post(
    "",
    response_model=DataResponse[SummaryReportResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.summary_reports.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_summary_report(
    request: Request,
    data: SummaryReportCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportResponse]:
    """Make a report. It is off, and sends nothing by itself, unless `is_enabled` is
    true."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await SummaryReportCoreService.create_report(
            db, data, principal.user.username
        )
    )


@router.patch(
    "/{report_id}",
    response_model=DataResponse[SummaryReportResponse],
    name="api.admin.summary_reports.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_summary_report(
    request: Request,
    report_id: UUID,
    data: SummaryReportUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportResponse]:
    """Change the fields sent; a field left out is unchanged. `is_enabled` switches it
    on or off."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await SummaryReportCoreService.update_report(
            db, report_id, data, principal.user.username
        )
    )


@router.post(
    "/{report_id}/send",
    response_model=DataResponse[SummaryReportSendResponse],
    status_code=status.HTTP_202_ACCEPTED,
    name="api.admin.summary_reports.send",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_send_summary_report(
    request: Request,
    report_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SummaryReportSendResponse]:
    """Make the report now and send it within a minute, to its provider's recipients
    (409 while one asked for is on its way). Read `last` to see how it went."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await SummaryReportSendCoreService.send_now(
            db, report_id, principal.user.username
        )
    )


@router.delete(
    "/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.summary_reports.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_summary_report(
    request: Request,
    report_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete a report, with the ones made of it."""
    enrich_span_from_user(principal.user)
    await SummaryReportCoreService.delete_report(db, report_id, principal.user.username)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
