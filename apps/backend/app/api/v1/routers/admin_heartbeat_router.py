"""
Admin API heartbeat router - checks whose job calls the server when it ends.

Reading takes any token; making, changing and deleting one takes an editor's. A
heartbeat's results, history, summary, alerts and status page items are those of
its check, by the same id.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import HealthStatusFilter, SearchFilter, TagFilter
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.schemas.heartbeat_schema import (
    HeartbeatCreate,
    HeartbeatPage,
    HeartbeatResponse,
    HeartbeatSchedule,
    HeartbeatSchedulePreview,
    HeartbeatUpdate,
)
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/heartbeats",
    tags=["Admin API: Heartbeats"],
    dependencies=[Depends(require_scope("checks"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "",
    response_model=DataResponse[HeartbeatPage],
    name="api.admin.heartbeats.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_heartbeats(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    tag: TagFilter = None,
    search: SearchFilter = None,
    status: HealthStatusFilter = None,
    enabled_only: bool = False,
) -> DataResponse[HeartbeatPage]:
    """One page of heartbeats, by name."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.list_heartbeats(
            db,
            principal.user.role,
            page=page,
            per_page=per_page,
            tag=tag,
            search=search,
            status=status,
            enabled_only=enabled_only,
        )
    )


@router.get(
    "/schedule-preview",
    response_model=DataResponse[HeartbeatSchedulePreview],
    name="api.admin.heartbeats.schedule_preview",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_preview_heartbeat_schedule(
    request: Request,
    principal: ApiUser,
    schedule: Annotated[HeartbeatSchedule, Query()],
) -> DataResponse[HeartbeatSchedulePreview]:
    """The next five times of a schedule that is not saved."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=AdminHeartbeatCoreService.preview_schedule(schedule))


@router.get(
    "/{check_id}/export",
    response_model=DataResponse[HeartbeatCreate],
    name="api.admin.heartbeats.export",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_export_heartbeat(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatCreate]:
    """Its settings, as a new heartbeat takes them; never its address."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.export_heartbeat(
            db, principal.user.role, check_id
        )
    )


@router.get(
    "/{check_id}",
    response_model=DataResponse[HeartbeatResponse],
    name="api.admin.heartbeats.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_heartbeat(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatResponse]:
    """One heartbeat; its address for an editor."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.get_heartbeat(
            db, principal.user.role, check_id
        )
    )


@router.post(
    "",
    response_model=DataResponse[HeartbeatResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.heartbeats.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_heartbeat(
    request: Request,
    data: HeartbeatCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatResponse]:
    """A new heartbeat, with the address its job is to call."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.create_heartbeat(
            db, principal.user.role, data
        )
    )


@router.patch(
    "/{check_id}",
    response_model=DataResponse[HeartbeatResponse],
    name="api.admin.heartbeats.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_heartbeat(
    request: Request,
    check_id: UUID,
    data: HeartbeatUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatResponse]:
    """Change the fields sent."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.update_heartbeat(
            db, principal.user.role, check_id, data
        )
    )


@router.post(
    "/{check_id}/replace-address",
    response_model=DataResponse[HeartbeatResponse],
    name="api.admin.heartbeats.replace_address",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_replace_heartbeat_address(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatResponse]:
    """Give it a new address: a job still calling the old one is refused."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.replace_address(
            db, principal.user.role, check_id
        )
    )


@router.delete(
    "/{check_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.heartbeats.destroy",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_heartbeat(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> None:
    """Delete the heartbeat and every result of it."""
    enrich_span_from_user(principal.user)
    await AdminHeartbeatCoreService.delete_heartbeat(db, check_id)
