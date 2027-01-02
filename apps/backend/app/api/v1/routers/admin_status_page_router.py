"""
Admin API status page router - status pages, addressed by their own id.

Reads take any API token; every change takes an editor's or an admin's, as in
the web UI.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import PublicFilter
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.admin_status_page_schema import (
    AdminStatusPage,
    AdminStatusPageCreate,
    AdminStatusPageItems,
    AdminStatusPageUpdate,
    StatusPagePage,
)
from app.schemas.envelope_schema import DataResponse
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.admin_status_page_core_service import (
    AdminStatusPageCoreService,
)

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/status-pages",
    tags=["Admin API: Status pages"],
    dependencies=[Depends(require_scope("status_pages"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "", response_model=DataResponse[StatusPagePage], name="api.admin.status_pages.index"
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_status_pages(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    is_public: PublicFilter = None,
) -> DataResponse[StatusPagePage]:
    """One page of status pages by name; only public or private ones with
    `is_public`."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminStatusPageCoreService.list_pages(
            db, page=page, per_page=per_page, is_public=is_public
        )
    )


@router.get(
    "/{status_page_id}",
    response_model=DataResponse[AdminStatusPage],
    name="api.admin.status_pages.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_status_page(
    request: Request,
    status_page_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AdminStatusPage]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminStatusPageCoreService.get_page(db, status_page_id)
    )


@router.post(
    "",
    response_model=DataResponse[AdminStatusPage],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.status_pages.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_status_page(
    request: Request,
    data: AdminStatusPageCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AdminStatusPage]:
    """A new page, private unless `is_public`; a taken slug is a 409."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminStatusPageCoreService.create_page(db, data))


@router.patch(
    "/{status_page_id}",
    response_model=DataResponse[AdminStatusPage],
    name="api.admin.status_pages.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_status_page(
    request: Request,
    status_page_id: UUID,
    data: AdminStatusPageUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AdminStatusPage]:
    """Change the fields sent."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminStatusPageCoreService.update_page(db, status_page_id, data)
    )


@router.put(
    "/{status_page_id}/items",
    response_model=DataResponse[AdminStatusPage],
    name="api.admin.status_page_items.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_set_status_page_items(
    request: Request,
    status_page_id: UUID,
    data: AdminStatusPageItems,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AdminStatusPage]:
    """Make exactly these items the page's, in this order."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminStatusPageCoreService.replace_items(db, status_page_id, data)
    )


@router.delete(
    "/{status_page_id}",
    response_model=DataResponse[MaintenanceJobResponse],
    status_code=status.HTTP_202_ACCEPTED,
    name="api.admin.status_pages.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_status_page(
    request: Request,
    status_page_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceJobResponse]:
    """Delete the page in the background.

    Poll `/api/v1/admin/maintenance-jobs/{id}` for the outcome.
    """
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminStatusPageCoreService.delete_page(
            db, status_page_id, principal.user.id
        )
    )
