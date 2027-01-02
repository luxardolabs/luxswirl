"""
Admin API shared script router - synthetic scripts that several checks run.

An editor reads them, as an editor reads a check's own script; making, changing and
deleting one takes an admin's token with `checks:admin`, since its code runs on every
agent its checks run on.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiAdmin, ApiEditor, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.envelope_schema import DataResponse
from app.schemas.shared_script_schema import (
    SharedScriptCreate,
    SharedScriptPage,
    SharedScriptUpdate,
    SharedScriptView,
)
from app.services.core.shared_script_core_service import SharedScriptCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/scripts",
    tags=["Admin API: Shared scripts"],
    dependencies=[Depends(require_scope("checks", admin_writes=True))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "", response_model=DataResponse[SharedScriptPage], name="api.admin.scripts.index"
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_scripts(
    request: Request,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DataResponse[SharedScriptPage]:
    """One page of shared scripts, by name, each with how many checks and agents run it."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await SharedScriptCoreService.list_scripts(
            db, page=page, per_page=per_page
        )
    )


@router.get(
    "/{script_id}",
    response_model=DataResponse[SharedScriptView],
    name="api.admin.scripts.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_script(
    request: Request,
    script_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SharedScriptView]:
    """One shared script, with how many checks and agents run it."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await SharedScriptCoreService.get_script(db, script_id))


@router.post(
    "",
    response_model=DataResponse[SharedScriptView],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.scripts.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_script(
    request: Request,
    data: SharedScriptCreate,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SharedScriptView]:
    """Keep a new shared script, for checks to name as `script_ref`."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await SharedScriptCoreService.create_script(
            db,
            principal.user.username,
            data,
            actor_is_admin=principal.actor_is_admin,
        )
    )


@router.patch(
    "/{script_id}",
    response_model=DataResponse[SharedScriptView],
    name="api.admin.scripts.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_script(
    request: Request,
    script_id: UUID,
    data: SharedScriptUpdate,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[SharedScriptView]:
    """Change a shared script. New code runs in every check that names it, on every
    agent that runs one, from its next heartbeat; the answer counts both."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await SharedScriptCoreService.update_script(
            db,
            principal.user.username,
            script_id,
            data,
            actor_is_admin=principal.actor_is_admin,
        )
    )


@router.delete(
    "/{script_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.scripts.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_script(
    request: Request,
    script_id: UUID,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> None:
    """Delete a shared script no check runs; one in use is refused (409)."""
    enrich_span_from_user(principal.user)
    await SharedScriptCoreService.delete_script(
        db, script_id, actor_is_admin=principal.actor_is_admin
    )
