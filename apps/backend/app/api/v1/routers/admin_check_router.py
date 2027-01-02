"""
Admin API check router - checks, addressed by their own id.

Reads take any API token; writes take an editor's or an admin's. A synthetic
check is an admin's alone, which the core service enforces.

The count and the bulk routes are declared before the `/{check_id}/...` ones, which would
otherwise take `count` or `bulk` as a check id.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._dry_run import DRY_RUN_RESPONSES
from app.api.deps import (
    ApiEditor,
    ApiUser,
    ScopedBulkCreate,
    ScopedBulkModify,
    require_scope,
)
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import (
    AgentIdFilter,
    CheckTypeFilter,
    HealthStatusFilter,
    SearchFilter,
    TagFilter,
)
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_check_schema import (
    AdminBulkChecks,
    AdminCheckClone,
    AdminCheckCreate,
    AdminCheckDependents,
    AdminCheckUpdate,
    BulkCheckResult,
    CheckCounts,
    CheckPage,
    DependentsChange,
)
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.check_schema import CheckResponse
from app.schemas.envelope_schema import DataResponse
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.admin_check_core_service import AdminCheckCoreService
from app.services.core.check_dry_run_core_service import CheckDryRunCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/checks",
    tags=["Admin API: Checks"],
    dependencies=[Depends(require_scope("checks"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get("", response_model=DataResponse[CheckPage], name="api.admin.checks.index")
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_checks(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    agent_id: AgentIdFilter = None,
    check_type: CheckTypeFilter = None,
    enabled_only: bool = False,
    tag: TagFilter = None,
    search: SearchFilter = None,
    status: HealthStatusFilter = None,
) -> DataResponse[CheckPage]:
    """One page of checks, each with its health: filter by agent, type, tag,
    enabled, health (up, down, unknown), or a name/target search."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.list_checks(
            db,
            principal.user.role,
            page=page,
            per_page=per_page,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            status=status,
        )
    )


@router.get(
    "/count",
    response_model=DataResponse[CheckCounts],
    name="api.admin.checks.count",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_count_checks(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    agent_id: AgentIdFilter = None,
    check_type: CheckTypeFilter = None,
    enabled_only: bool = False,
    tag: TagFilter = None,
    search: SearchFilter = None,
    status: HealthStatusFilter = None,
) -> DataResponse[CheckCounts]:
    """How many checks the list's filters match, and how many of those carry each
    tag, most used first."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.count_checks(
            db,
            principal.user.role,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            status=status,
        )
    )


@router.post(
    "/bulk/enable",
    response_model=DataResponse[BulkCheckResult],
    # What only a dry run says is left out of the answer of one that is none.
    response_model_exclude_unset=True,
    name="api.admin.checks.bulk_enable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_bulk_enable_checks(
    request: Request,
    data: AdminBulkChecks,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[BulkCheckResult]:
    """Enable every check named, now; with `dry_run`, say what it would do."""
    enrich_span_from_user(principal.user)
    if data.dry_run:
        return DataResponse(
            data=await CheckDryRunCoreService.set_enabled(
                db, data, enabled=True, actor_is_admin=principal.actor_is_admin
            )
        )
    return DataResponse(
        data=await AdminCheckCoreService.bulk_set_enabled(
            db, data, enabled=True, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/bulk/disable",
    response_model=DataResponse[BulkCheckResult],
    # What only a dry run says is left out of the answer of one that is none.
    response_model_exclude_unset=True,
    name="api.admin.checks.bulk_disable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_bulk_disable_checks(
    request: Request,
    data: AdminBulkChecks,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[BulkCheckResult]:
    """Disable every check named, now; with `dry_run`, say what it would do."""
    enrich_span_from_user(principal.user)
    if data.dry_run:
        return DataResponse(
            data=await CheckDryRunCoreService.set_enabled(
                db, data, enabled=False, actor_is_admin=principal.actor_is_admin
            )
        )
    return DataResponse(
        data=await AdminCheckCoreService.bulk_set_enabled(
            db, data, enabled=False, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/bulk/delete",
    response_model=DataResponse[MaintenanceJobResponse | BulkCheckResult],
    status_code=status.HTTP_202_ACCEPTED,
    responses=DRY_RUN_RESPONSES,
    name="api.admin.checks.bulk_delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_bulk_delete_checks(
    request: Request,
    response: Response,
    data: AdminBulkChecks,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceJobResponse | BulkCheckResult]:
    """Delete every check named, and its results, in the background; with `dry_run`,
    say what it would do.

    Poll `/api/v1/admin/maintenance-jobs/{id}` for the outcome.
    """
    enrich_span_from_user(principal.user)
    if data.dry_run:
        response.status_code = status.HTTP_200_OK
        return DataResponse(
            data=await CheckDryRunCoreService.delete(
                db, data, actor_is_admin=principal.actor_is_admin
            )
        )
    return DataResponse(
        data=await AdminCheckCoreService.enqueue_bulk_delete(
            db, principal.user.id, data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/bulk/modify",
    response_model=DataResponse[MaintenanceJobResponse | BulkCheckResult],
    status_code=status.HTTP_202_ACCEPTED,
    responses=DRY_RUN_RESPONSES,
    name="api.admin.checks.bulk_modify",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_bulk_modify_checks(
    request: Request,
    response: Response,
    data: ScopedBulkModify,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceJobResponse | BulkCheckResult]:
    """Change, move to another agent, or assign an alert to every check named,
    in the background; with `dry_run`, say what it would do. Assigning an alert needs
    `alerts:write` too. Poll `/api/v1/admin/maintenance-jobs/{id}` for the outcome.
    """
    enrich_span_from_user(principal.user)
    if data.dry_run:
        response.status_code = status.HTTP_200_OK
        return DataResponse(
            data=await CheckDryRunCoreService.modify(
                db, data, actor_is_admin=principal.actor_is_admin
            )
        )
    return DataResponse(
        data=await AdminCheckCoreService.enqueue_bulk_modify(
            db, principal.user.id, data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/bulk/create",
    response_model=DataResponse[MaintenanceJobResponse | BulkCheckResult],
    status_code=status.HTTP_202_ACCEPTED,
    responses=DRY_RUN_RESPONSES,
    name="api.admin.checks.bulk_create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_bulk_create_checks(
    request: Request,
    response: Response,
    data: ScopedBulkCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceJobResponse | BulkCheckResult]:
    """Create one check per URL on an agent, in the background; with `dry_run`, say
    what it would do. Poll `/api/v1/admin/maintenance-jobs/{id}` for the outcome.
    """
    enrich_span_from_user(principal.user)
    if data.dry_run:
        response.status_code = status.HTTP_200_OK
        return DataResponse(data=await CheckDryRunCoreService.create(db, data))
    return DataResponse(
        data=await CheckTransferCoreService.enqueue_bulk_create(
            db, principal.user.id, data.agent_id, data.items, data.alert_ids
        )
    )


@router.get(
    "/{check_id}",
    response_model=DataResponse[CheckResponse],
    name="api.admin.checks.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_check(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.get_check(db, principal.user.role, check_id)
    )


@router.post(
    "",
    response_model=DataResponse[CheckResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.checks.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_check(
    request: Request,
    data: AdminCheckCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.create_check(
            db, principal.user.role, data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.patch(
    "/{check_id}",
    response_model=DataResponse[CheckResponse],
    name="api.admin.checks.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_check(
    request: Request,
    check_id: UUID,
    data: AdminCheckUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.update_check(
            db,
            principal.user.role,
            check_id,
            data,
            actor_is_admin=principal.actor_is_admin,
        )
    )


@router.delete(
    "/{check_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.checks.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_check(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    enrich_span_from_user(principal.user)
    await AdminCheckCoreService.delete_check(
        db, check_id, actor_is_admin=principal.actor_is_admin
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{check_id}/clone",
    response_model=DataResponse[CheckResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.checks.clone",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_clone_check(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    data: AdminCheckClone | None = None,
) -> DataResponse[CheckResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.clone_check(
            db,
            principal.user.role,
            check_id,
            data or AdminCheckClone(),
            actor_is_admin=principal.actor_is_admin,
            may_assign_alerts=principal.may_assign_alerts,
        )
    )


@router.post(
    "/{check_id}/enable",
    response_model=DataResponse[CheckResponse],
    name="api.admin.checks.enable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_enable_check(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.set_enabled(
            db,
            principal.user.role,
            check_id,
            enabled=True,
            actor_is_admin=principal.actor_is_admin,
        )
    )


@router.post(
    "/{check_id}/disable",
    response_model=DataResponse[CheckResponse],
    name="api.admin.checks.disable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_disable_check(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.set_enabled(
            db,
            principal.user.role,
            check_id,
            enabled=False,
            actor_is_admin=principal.actor_is_admin,
        )
    )


@router.get(
    "/{check_id}/dependents",
    response_model=DataResponse[list[CheckResponse]],
    name="api.admin.check_dependents.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_check_dependents(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[list[CheckResponse]]:
    """The checks that depend on this one; a heartbeat names its own parent."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.list_dependents(
            db, principal.user.role, check_id
        )
    )


@router.put(
    "/{check_id}/dependents",
    response_model=DataResponse[DependentsChange],
    name="api.admin.check_dependents.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_set_check_dependents(
    request: Request,
    check_id: UUID,
    data: AdminCheckDependents,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[DependentsChange]:
    """Make exactly these checks depend on this one; any other is detached, but for its
    heartbeats, which name their own parent."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminCheckCoreService.set_dependents(
            db, check_id, data, actor_is_admin=principal.actor_is_admin
        )
    )
