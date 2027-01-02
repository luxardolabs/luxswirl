"""
Admin API platform alert router - the alerts about LuxSwirl itself.

Apart from `/alerts`, whose published contract is of alerts about checks. Reads take any
API token; every change takes an editor's, as an alert's does.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.platform_alert_schema import (
    PlatformAlertCreate,
    PlatformAlertList,
    PlatformAlertResponse,
    PlatformAlertUpdate,
)
from app.services.core.platform_alert_core_service import PlatformAlertCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/platform-alerts",
    tags=["Admin API: Platform alerts"],
    dependencies=[Depends(require_scope("alerts"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "",
    response_model=DataResponse[PlatformAlertList],
    name="api.admin.platform_alerts.index",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_platform_alerts(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[PlatformAlertList]:
    """Every alert about LuxSwirl itself, by name."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await PlatformAlertCoreService.list_alerts(db))


@router.get(
    "/{alert_id}",
    response_model=DataResponse[PlatformAlertResponse],
    name="api.admin.platform_alerts.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_platform_alert(
    request: Request,
    alert_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[PlatformAlertResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(data=await PlatformAlertCoreService.get_alert(db, alert_id))


@router.post(
    "",
    response_model=DataResponse[PlatformAlertResponse],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.platform_alerts.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_create_platform_alert(
    request: Request,
    data: PlatformAlertCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[PlatformAlertResponse]:
    """Make one. It tells of a problem that goes on already within a minute."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await PlatformAlertCoreService.create_alert(db, data))


@router.patch(
    "/{alert_id}",
    response_model=DataResponse[PlatformAlertResponse],
    name="api.admin.platform_alerts.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_platform_alert(
    request: Request,
    alert_id: UUID,
    data: PlatformAlertUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[PlatformAlertResponse]:
    """Change the fields sent; a field left out is unchanged."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await PlatformAlertCoreService.update_alert(db, alert_id, data)
    )


@router.delete(
    "/{alert_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.platform_alerts.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_platform_alert(
    request: Request,
    alert_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete it: it tells nobody again."""
    enrich_span_from_user(principal.user)
    await PlatformAlertCoreService.delete_alert(db, alert_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
