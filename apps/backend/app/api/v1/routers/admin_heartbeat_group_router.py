"""
Admin API heartbeat group router - one key for the jobs of many machines, and the
heartbeats it made.

Reading takes any token; making, changing and deleting a group, and its key, take an
editor's. A heartbeat of a group is changed and deleted as any other, by its own id.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.schemas.heartbeat_group_schema import (
    HeartbeatGroupCreate,
    HeartbeatGroupPage,
    HeartbeatGroupResponse,
    HeartbeatGroupUpdate,
)
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/heartbeat-groups",
    tags=["Admin API: Heartbeats"],
    dependencies=[Depends(require_scope("checks"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "",
    response_model=DataResponse[HeartbeatGroupPage],
    name="api.admin.heartbeat_groups.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_heartbeat_groups(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DataResponse[HeartbeatGroupPage]:
    """One page of groups, by name."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await HeartbeatGroupCoreService.list_groups(
            db, principal.user.role, page=page, per_page=per_page
        )
    )


@router.get(
    "/{group_id}",
    response_model=DataResponse[HeartbeatGroupResponse],
    name="api.admin.heartbeat_groups.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_heartbeat_group(
    request: Request,
    group_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatGroupResponse]:
    """One group with every heartbeat its key made; the key for an editor."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await HeartbeatGroupCoreService.get_group(
            db, principal.user.role, group_id
        )
    )


@router.post(
    "",
    response_model=DataResponse[HeartbeatGroupResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.heartbeat_groups.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_heartbeat_group(
    request: Request,
    data: HeartbeatGroupCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatGroupResponse]:
    """A new group, with the address its jobs are to call."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await HeartbeatGroupCoreService.create_group(db, principal.user.role, data)
    )


@router.patch(
    "/{group_id}",
    response_model=DataResponse[HeartbeatGroupResponse],
    name="api.admin.heartbeat_groups.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_heartbeat_group(
    request: Request,
    group_id: UUID,
    data: HeartbeatGroupUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatGroupResponse]:
    """Change the fields sent; the heartbeats it has stay as they are."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await HeartbeatGroupCoreService.update_group(
            db, principal.user.role, group_id, data
        )
    )


@router.post(
    "/{group_id}/replace-key",
    response_model=DataResponse[HeartbeatGroupResponse],
    name="api.admin.heartbeat_groups.replace_key",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_replace_heartbeat_group_key(
    request: Request,
    group_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatGroupResponse]:
    """Give it a new key: every job still calling with the old one is refused."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await HeartbeatGroupCoreService.replace_key(
            db, principal.user.role, group_id
        )
    )


@router.post(
    "/{group_id}/revoke-key",
    response_model=DataResponse[HeartbeatGroupResponse],
    name="api.admin.heartbeat_groups.revoke_key",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_revoke_heartbeat_group_key(
    request: Request,
    group_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatGroupResponse]:
    """Refuse its key, with none in its place: its heartbeats go down as their calls
    are missed."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await HeartbeatGroupCoreService.revoke_key(
            db, principal.user.role, group_id
        )
    )


@router.delete(
    "/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.heartbeat_groups.destroy",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_heartbeat_group(
    request: Request,
    group_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> None:
    """Delete the group and its key. Its heartbeats stay, each at an address of its
    own."""
    enrich_span_from_user(principal.user)
    await HeartbeatGroupCoreService.delete_group(db, group_id)
