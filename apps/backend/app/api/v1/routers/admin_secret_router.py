"""
Admin API secret router - the credentials checks refer to by name.

An editor lists them, to refer to one; making and changing them is an admin's. No
answer holds a value.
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
from app.schemas.stored_secret_schema import (
    StoredSecretCreate,
    StoredSecretPage,
    StoredSecretUpdate,
    StoredSecretView,
)
from app.services.core.stored_secret_core_service import StoredSecretCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/secrets",
    tags=["Admin API: Secrets"],
    dependencies=[Depends(require_scope("secrets", admin_writes=True))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "", response_model=DataResponse[StoredSecretPage], name="api.admin.secrets.index"
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_secrets(
    request: Request,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DataResponse[StoredSecretPage]:
    """One page of secrets, by name, without their values."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await StoredSecretCoreService.list_secrets(
            db, page=page, per_page=per_page
        )
    )


@router.get(
    "/{secret_id}",
    response_model=DataResponse[StoredSecretView],
    name="api.admin.secrets.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_secret(
    request: Request,
    secret_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[StoredSecretView]:
    """One secret, without its value."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await StoredSecretCoreService.get_secret(db, secret_id))


@router.post(
    "",
    response_model=DataResponse[StoredSecretView],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.secrets.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_secret(
    request: Request,
    data: StoredSecretCreate,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[StoredSecretView]:
    """Keep a new secret. Its value is not in this answer, nor in any other."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await StoredSecretCoreService.create_secret(
            db, principal.user.username, data
        )
    )


@router.patch(
    "/{secret_id}",
    response_model=DataResponse[StoredSecretView],
    name="api.admin.secrets.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_secret(
    request: Request,
    secret_id: UUID,
    data: StoredSecretUpdate,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[StoredSecretView]:
    """Change a secret, or give it a new value: its checks use it from their agent's
    next heartbeat."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await StoredSecretCoreService.update_secret(
            db, principal.user.username, secret_id, data
        )
    )


@router.delete(
    "/{secret_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.secrets.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_secret(
    request: Request,
    secret_id: UUID,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> None:
    """Delete a secret no check refers to; one in use is refused (409)."""
    enrich_span_from_user(principal.user)
    await StoredSecretCoreService.delete_secret(db, principal.user.username, secret_id)
