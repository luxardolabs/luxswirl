"""
Admin API alerting router - whether alerting works, the alerts an install lacks, and the
address outside that is told the server is alive.

Any token whose scopes grant each family it reads may ask how alerting is; an editor's
snoozes a problem, makes the missing alerts and accepts a finding; the outside address is an admin's.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiAdmin, ApiEditor, ApiUser, require_scope, require_scopes
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.models.enum_model import AlertingFinding
from app.schemas.alerting_health_schema import (
    AcceptedFindingShown,
    AlertingHealth,
    FindingAccept,
    SnoozeProblem,
    StarterAlertsCreate,
    StarterAlertsMade,
)
from app.schemas.envelope_schema import DataResponse
from app.schemas.outside_watch_schema import (
    OutsideCallResult,
    OutsideWatchState,
    OutsideWatchUpdate,
)
from app.schemas.platform_health_schema import PlatformProblemShown
from app.services.core.alerting_choice_core_service import AlertingChoiceCoreService
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.alive_call_core_service import AliveCallCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/alerting",
    tags=["Admin API: Alerting"],
    dependencies=[Depends(require_scope("alerts"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get(
    "",
    response_model=DataResponse[AlertingHealth],
    name="api.admin.alerting.show",
    dependencies=[
        Depends(require_scopes("checks:read", "agents:read", "notifications:read"))
    ],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_alerting_health(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AlertingHealth]:
    """Whether anybody would be told of an outage: what is wrong with LuxSwirl itself,
    the providers that fail, the checks no alert covers, what is off or held back."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AlertingHealthCoreService.read(db, principal.user.role)
    )


@router.post(
    "/starter-alerts",
    response_model=DataResponse[StarterAlertsMade],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.alerting.starter_alerts",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_add_starter_alerts(
    request: Request,
    data: StarterAlertsCreate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[StarterAlertsMade]:
    """Make the alerts an install should have and has none of: a check down, an agent
    offline, a silent check, a certificate, and LuxSwirl itself."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AlertingHealthCoreService.add_starters(db, data))


@router.put(
    "/accepted/{finding}",
    response_model=DataResponse[AcceptedFindingShown],
    name="api.admin.alerting.accepted.set",
    dependencies=[Depends(require_scopes("checks:read"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_accept_alerting_finding(
    request: Request,
    finding: AlertingFinding,
    data: FindingAccept,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AcceptedFindingShown]:
    """Leave a finding that is a choice as it is: alerting is in order without it. It
    comes back when it gets worse, and what is broken cannot be accepted."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AlertingChoiceCoreService.accept(
            db, finding, data, principal.user.username
        )
    )


@router.delete(
    "/accepted/{finding}",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.alerting.accepted.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_take_back_alerting_finding(
    request: Request,
    finding: AlertingFinding,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Show an accepted finding as something to see to again."""
    enrich_span_from_user(principal.user)
    await AlertingChoiceCoreService.take_back(db, finding, principal.user.username)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/problems/{problem_id}/snooze",
    response_model=DataResponse[PlatformProblemShown],
    name="api.admin.alerting.problems.snooze",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_snooze_platform_problem(
    request: Request,
    problem_id: UUID,
    data: SnoozeProblem,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[PlatformProblemShown]:
    """Tell nobody of a problem of LuxSwirl's own for a while, a day at most."""
    enrich_span_from_user(principal.user)
    problem = await AlertingHealthCoreService.snooze(
        db, problem_id, data.minutes, principal.user.username
    )
    return DataResponse(
        data=problem.named_for(
            notifications=principal.may_read_notifications,
            agents=principal.may_read_agents,
        )
    )


@router.delete(
    "/problems/{problem_id}/snooze",
    response_model=DataResponse[PlatformProblemShown],
    name="api.admin.alerting.problems.unsnooze",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_unsnooze_platform_problem(
    request: Request,
    problem_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[PlatformProblemShown]:
    """Tell of the problem again."""
    enrich_span_from_user(principal.user)
    problem = await AlertingHealthCoreService.snooze(
        db, problem_id, None, principal.user.username
    )
    return DataResponse(
        data=problem.named_for(
            notifications=principal.may_read_notifications,
            agents=principal.may_read_agents,
        )
    )


@router.put(
    "/outside-watch",
    response_model=DataResponse[OutsideWatchState],
    name="api.admin.alerting.outside_watch.update",
    dependencies=[Depends(require_scopes("alerts:admin"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_set_outside_watch(
    request: Request,
    data: OutsideWatchUpdate,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[OutsideWatchState]:
    """Give the address outside this server that is told it is alive, or change how
    often. It is called at once, and shown again by its host alone."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AliveCallCoreService.configure(db, data))


@router.post(
    "/outside-watch/call",
    response_model=DataResponse[OutsideCallResult],
    name="api.admin.alerting.outside_watch.call",
    dependencies=[Depends(require_scopes("alerts:admin"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_call_outside_watch(
    request: Request, principal: ApiAdmin
) -> DataResponse[OutsideCallResult]:
    """Call the address now, and say how it went."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AliveCallCoreService.call_now())


@router.delete(
    "/outside-watch",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.alerting.outside_watch.delete",
    dependencies=[Depends(require_scopes("alerts:admin"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_outside_watch(
    request: Request,
    principal: ApiAdmin,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Forget the address: whatever watches there soon says that the calls stopped."""
    enrich_span_from_user(principal.user)
    await AliveCallCoreService.forget(db)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
