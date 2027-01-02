"""
Admin API outage router - who is on a check's outage.

Any role's token may say so, as any may snooze an alert, and it needs what a snooze does
(`alerts:write`) beside reading checks. The outages themselves are read at
`/checks/outages` (`admin_insight_router.py`).
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiUser, require_scope, require_scopes
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.outage_acknowledgement_schema import (
    OutageAcknowledge,
    OutageAcknowledged,
)
from app.services.core.outage_acknowledgement_core_service import (
    OutageAcknowledgementCoreService,
)

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/checks",
    tags=["Admin API: Insights"],
    dependencies=[
        Depends(require_scope("alerts")),
        Depends(require_scopes("checks:read")),
    ],
)

LIMIT = settings.security.admin_api_rate_limit


@router.post(
    "/{check_id}/outages/acknowledgement",
    response_model=DataResponse[OutageAcknowledged],
    name="api.admin.outage_acknowledgements.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_acknowledge_outage(
    request: Request,
    check_id: UUID,
    data: OutageAcknowledge,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[OutageAcknowledged]:
    """Say that the token's user is on the outage of the check that goes on. Whoever
    said so first stays; no notification is held back."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await OutageAcknowledgementCoreService.acknowledge(
            db, principal.user.username, check_id, data.started_at
        )
    )


@router.delete(
    "/{check_id}/outages/acknowledgement",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.outage_acknowledgements.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_withdraw_outage_acknowledgement(
    request: Request,
    check_id: UUID,
    outage: Annotated[OutageAcknowledge, Query()],
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Say that nobody is on the outage of the check that goes on, whoever said that
    they were."""
    enrich_span_from_user(principal.user)
    await OutageAcknowledgementCoreService.withdraw(
        db, principal.user.username, check_id, outage.started_at
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
