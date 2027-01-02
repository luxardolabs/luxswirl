"""
Admin API check transfer router - an agent's checks, exported and imported.

Both take an admin's token, as the web UI's import/export panel does: an
export carries every check's target, credentials included, and an import may
replace any of the agent's checks.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._dry_run import DRY_RUN_RESPONSES
from app.api.deps import ApiAdmin, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_check_schema import AdminCheckImport, BulkCheckResult
from app.schemas.envelope_schema import DataResponse
from app.schemas.import_export_schema import CheckExportDocument
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.check_dry_run_core_service import CheckDryRunCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/agents/{agent_id}/checks",
    tags=["Admin API: Checks"],
    dependencies=[Depends(require_scope("checks", admin_writes=True))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "/export",
    response_model=DataResponse[CheckExportDocument],
    name="api.admin.agent_checks.export",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_export_agent_checks(
    request: Request,
    agent_id: UUID,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    with_credentials: Annotated[
        bool, Query(description="Header values and bodies too, in plain text")
    ] = False,
) -> DataResponse[CheckExportDocument]:
    """The agent's checks in the form `import` takes back. Header values and bodies are
    left out, and named in `left_out`, unless `with_credentials`."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await CheckTransferCoreService.export_document(
            db, agent_id, with_credentials=with_credentials
        )
    )


@router.post(
    "/import",
    response_model=DataResponse[MaintenanceJobResponse | BulkCheckResult],
    status_code=status.HTTP_202_ACCEPTED,
    responses=DRY_RUN_RESPONSES,
    name="api.admin.agent_checks.import",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_import_agent_checks(
    request: Request,
    response: Response,
    agent_id: UUID,
    data: AdminCheckImport,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceJobResponse | BulkCheckResult]:
    """Import checks onto the agent in the background; with `dry_run`, say what it
    would do. Poll `/api/v1/admin/maintenance-jobs/{id}` for the outcome.
    """
    enrich_span_from_user(principal.user)
    if data.dry_run:
        response.status_code = status.HTTP_200_OK
        return DataResponse(
            data=await CheckDryRunCoreService.import_checks(db, agent_id, data)
        )
    return DataResponse(
        data=await CheckTransferCoreService.enqueue_import_checks(
            db, principal.user.id, agent_id, data.mode, data.checks
        )
    )
