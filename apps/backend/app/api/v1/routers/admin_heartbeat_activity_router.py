"""
Admin API heartbeat activity router - the calls of a heartbeat's job, and its runs.

Any token reads when each call came and what it meant; what the job sent, and where it
called from, an editor's alone.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BeforeValidator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import empty_to_none
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.models.enum_model import HeartbeatCallKind
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.schemas.heartbeat_activity_schema import (
    HeartbeatCallDetail,
    HeartbeatCallPage,
    HeartbeatRunPage,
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
    "/{check_id}/calls",
    response_model=DataResponse[HeartbeatCallPage],
    name="api.admin.heartbeats.calls",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_heartbeat_calls(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    kind: Annotated[
        HeartbeatCallKind | None, BeforeValidator(empty_to_none), Query()
    ] = None,
) -> DataResponse[HeartbeatCallPage]:
    """One page of the calls its job made, the newest first, without their texts. The
    newest 1,000 are kept."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.list_calls(
            db,
            principal.user.role,
            check_id,
            page=page,
            per_page=per_page,
            kind=kind,
        )
    )


@router.get(
    "/{check_id}/calls/{call_id}",
    response_model=DataResponse[HeartbeatCallDetail],
    name="api.admin.heartbeats.call",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_heartbeat_call(
    request: Request,
    check_id: UUID,
    call_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[HeartbeatCallDetail]:
    """One call, with the end of what the job sent for an editor."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.get_call(
            db, principal.user.role, check_id, call_id
        )
    )


@router.get(
    "/{check_id}/runs",
    response_model=DataResponse[HeartbeatRunPage],
    name="api.admin.heartbeats.runs",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_heartbeat_runs(
    request: Request,
    check_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DataResponse[HeartbeatRunPage]:
    """One page of the runs its job said it started, the newest first: when each
    began and ended, how long it took and how it ended. The newest 1,000 are kept."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminHeartbeatCoreService.list_runs(
            db, check_id, page=page, per_page=per_page
        )
    )
