"""
Admin API check run router - try a check before it is saved, or run a saved one now.

An editor's, and an admin's alone for a synthetic check, which the core service
enforces. A run takes as long as its agent does, so asking answers 202 with the run,
and reading it can wait for its end.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, require_scope
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.models.enum_model import UserRole
from app.schemas.admin_check_schema import AdminCheckCreate
from app.schemas.check_run_schema import (
    MAX_WAIT_SECONDS,
    CheckRunResponse,
    RunCheckNow,
)
from app.schemas.envelope_schema import DataResponse
from app.services.core.check_run_core_service import CheckRunCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/checks",
    tags=["Admin API: Check runs"],
    dependencies=[Depends(require_scope("checks"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.post(
    "/test",
    response_model=DataResponse[CheckRunResponse],
    status_code=status.HTTP_202_ACCEPTED,
    name="api.admin.check_tests.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_test_check(
    request: Request,
    data: AdminCheckCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckRunResponse]:
    """Run a check once on its `agent_id` without saving it: the body a create takes.
    Nothing is stored as a result and nobody is notified. Its name, tags, parent,
    alerts and assignment are not read, and it is not retried."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await CheckRunCoreService.ask_to_test(
            db,
            data.agent_id,
            data.to_check_create(),
            asker_id=principal.user.id,
            actor_is_admin=principal.actor_is_admin,
            token_id=principal.token_id,
        )
    )


@router.post(
    "/{check_id}/run",
    response_model=DataResponse[CheckRunResponse],
    status_code=status.HTTP_202_ACCEPTED,
    name="api.admin.check_runs.create",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_run_check_now(
    request: Request,
    check_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    data: RunCheckNow | None = None,
) -> DataResponse[CheckRunResponse]:
    """Run a saved check now. An enabled check's result is stored, and judged by its
    alerts, as a scheduled run's is; a disabled check's is neither."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await CheckRunCoreService.ask_to_run(
            db,
            check_id,
            agent_id=data.agent_id if data else None,
            asker_id=principal.user.id,
            actor_is_admin=principal.actor_is_admin,
            token_id=principal.token_id,
        )
    )


@router.get(
    "/runs/{run_id}",
    response_model=DataResponse[CheckRunResponse],
    name="api.admin.check_runs.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_check_run(
    request: Request,
    run_id: UUID,
    principal: ApiEditor,
    wait: Annotated[
        int,
        Query(
            ge=0,
            le=MAX_WAIT_SECONDS,
            description="Seconds to wait for the run to end before it is answered "
            "as it is",
        ),
    ] = 0,
) -> DataResponse[CheckRunResponse]:
    """A run you asked for (any, for an admin), kept for an hour after it ended."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await CheckRunCoreService.wait_for(
            run_id,
            wait,
            reader_id=principal.user.id,
            reads_any=principal.user.role == UserRole.ADMIN,
            token_id=principal.token_id,
        )
    )
