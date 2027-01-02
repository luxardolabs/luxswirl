"""
Admin API maintenance window router - planned work, while which notifications about
what a window covers are held.

Reads take any API token; every change takes an editor's, as an alert's does.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import MaintenanceStateFilter
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.schemas.maintenance_window_schema import (
    MaintenanceWindowCreate,
    MaintenanceWindowPage,
    MaintenanceWindowResponse,
    MaintenanceWindowUpdate,
)
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/maintenance-windows",
    tags=["Admin API: Maintenance windows"],
    dependencies=[Depends(require_scope("alerts"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "",
    response_model=DataResponse[MaintenanceWindowPage],
    name="api.admin.maintenance_windows.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_maintenance_windows(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    state: MaintenanceStateFilter = None,
) -> DataResponse[MaintenanceWindowPage]:
    """One page of windows: those open, those to come, then those over."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await MaintenanceWindowCoreService.list_windows(
            db, page=page, per_page=per_page, state=state
        )
    )


@router.get(
    "/{window_id}",
    response_model=DataResponse[MaintenanceWindowResponse],
    name="api.admin.maintenance_windows.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_maintenance_window(
    request: Request,
    window_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceWindowResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await MaintenanceWindowCoreService.get_window(db, window_id)
    )


@router.post(
    "",
    response_model=DataResponse[MaintenanceWindowResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.maintenance_windows.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_maintenance_window(
    request: Request,
    data: MaintenanceWindowCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceWindowResponse]:
    """Make a window. The answer says how many checks it covers now."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await MaintenanceWindowCoreService.create_window(
            db, data, principal.user.username
        )
    )


@router.patch(
    "/{window_id}",
    response_model=DataResponse[MaintenanceWindowResponse],
    name="api.admin.maintenance_windows.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_maintenance_window(
    request: Request,
    window_id: UUID,
    data: MaintenanceWindowUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceWindowResponse]:
    """Change the fields sent; a field left out is unchanged."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await MaintenanceWindowCoreService.update_window(
            db, window_id, data, principal.user.username
        )
    )


@router.post(
    "/{window_id}/end",
    response_model=DataResponse[MaintenanceWindowResponse],
    name="api.admin.maintenance_windows.end",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_end_maintenance_window(
    request: Request,
    window_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceWindowResponse]:
    """Close an open window now (409 when it is not open). A weekly one opens again
    on its next day."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await MaintenanceWindowCoreService.end_window(
            db, window_id, principal.user.username
        )
    )


@router.delete(
    "/{window_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.maintenance_windows.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_maintenance_window(
    request: Request,
    window_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete a window. What an open one held is told of if it still goes on."""
    enrich_span_from_user(principal.user)
    await MaintenanceWindowCoreService.delete_window(
        db, window_id, principal.user.username
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
