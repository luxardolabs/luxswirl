"""
Admin API agent router - agents, addressed by their own id.

Reads take any API token; every change takes an editor's or an admin's, as in
the web UI. What only an admin may do (moving or removing a synthetic check)
the core service enforces.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApiEditor, ApiUser, require_scope, require_scopes
from app.core.config import settings
from app.core.openapi_operations import HandlerNamedRoute
from app.core.query_params import SearchFilter
from app.core.rate_limit import api_token_rate_limit_key, limiter
from app.core.request_helpers import site_url_from_request
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_agent_schema import (
    AdminAgentReason,
    AdminAgentUpdate,
    AgentKey,
    AgentPage,
)
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.agent_install_schema import AgentInstall
from app.schemas.agent_run_schema import RUNS_KEPT, AgentRunHistory
from app.schemas.agent_schema import AgentResponse
from app.schemas.envelope_schema import DataResponse
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.admin_agent_core_service import AdminAgentCoreService
from app.services.core.agent_install_core_service import AgentInstallCoreService

router = APIRouter(
    route_class=HandlerNamedRoute,
    prefix="/agents",
    tags=["Admin API: Agents"],
    dependencies=[Depends(require_scope("agents"))],
)

LIMIT = settings.security.admin_api_rate_limit


@router.get("", response_model=DataResponse[AgentPage], name="api.admin.agents.index")
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_list_agents(
    request: Request,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: Annotated[int, Query(ge=1, le=200)] = 50,
    search: SearchFilter = None,
    archived: bool = False,
    exclude_pending: bool = False,
) -> DataResponse[AgentPage]:
    """One page of agents: search name, hostname or address; archived ones only
    when `archived`; pending and rejected ones left out with `exclude_pending`."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.list_agents(
            db,
            page=page,
            per_page=per_page,
            search=search,
            archived=archived,
            exclude_pending=exclude_pending,
        )
    )


@router.get(
    "/install",
    response_model=DataResponse[AgentInstall],
    name="api.admin.agent_install.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_agent_install(
    request: Request,
    principal: ApiUser,
    server_url: Annotated[
        str | None,
        Query(
            max_length=300,
            description="The server's address as the new machine reaches it; the one "
            "this call was made to when left out",
        ),
    ] = None,
    agent_name: Annotated[
        str | None, Query(min_length=1, max_length=255, description="The agent's id")
    ] = None,
) -> DataResponse[AgentInstall]:
    """The compose.yml that starts an agent of this release on another machine, and the
    steps around it. It holds no registration key."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=AgentInstallCoreService.install(
            site_url_from_request(request), server_url=server_url, agent_name=agent_name
        )
    )


@router.get(
    "/{agent_id}",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.show",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminAgentCoreService.get_agent(db, agent_id))


@router.get(
    "/{agent_id}/runs",
    response_model=DataResponse[AgentRunHistory],
    name="api.admin.agents.runs",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_get_agent_runs(
    request: Request,
    agent_id: UUID,
    principal: ApiUser,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    limit: Annotated[int, Query(ge=1, le=RUNS_KEPT)] = 50,
) -> DataResponse[AgentRunHistory]:
    """When the agent ran and how each run ended: stopped cleanly, or went silent.

    `runs` holds its newest `limit`; the counts, the average uptime and the share of
    clean stops are of every run kept, the newest 200.
    """
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.get_runs(db, agent_id, limit=limit)
    )


@router.patch(
    "/{agent_id}",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.update",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_update_agent(
    request: Request,
    agent_id: UUID,
    data: AdminAgentUpdate,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    """Change the agent's name, tags or configuration (the fields sent)."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.update_agent(
            db, agent_id, data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.delete(
    "/{agent_id}",
    response_model=DataResponse[MaintenanceJobResponse],
    status_code=status.HTTP_202_ACCEPTED,
    name="api.admin.agents.delete",
    # The agent's checks are deleted with it.
    dependencies=[Depends(require_scopes("checks:write"))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_delete_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[MaintenanceJobResponse]:
    """Delete the agent, its checks and their results in the background.

    A replicate or distribute check it owns goes with it, so it stops on the other
    agents that run it too.

    Poll `/api/v1/admin/maintenance-jobs/{id}` for the outcome.
    """
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.enqueue_delete(
            db, principal.user.id, agent_id, actor_is_admin=principal.actor_is_admin
        )
    )


# ── Lifecycle ────────────────────────────────────────────────────────────────


@router.post(
    "/{agent_id}/approve",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.approve",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_approve_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    """Admit a pending or rejected agent; it fetches its key itself."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "approve", actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/reject",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.reject",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_reject_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    data: AdminAgentReason | None = None,
) -> DataResponse[AgentResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "reject", data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/pause",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.pause",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_pause_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    data: AdminAgentReason | None = None,
) -> DataResponse[AgentResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "pause", data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/resume",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.resume",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_resume_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "resume", actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/disable",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.disable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_disable_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    data: AdminAgentReason | None = None,
) -> DataResponse[AgentResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "disable", data, actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/enable",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.enable",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_enable_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "enable", actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/archive",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.archive",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_archive_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    """Retire the agent: it gets no checks, while it and its history are kept."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "archive", actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/restore",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.restore",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_restore_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    """Bring an archived agent back as disabled."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "restore", actor_is_admin=principal.actor_is_admin
        )
    )


@router.post(
    "/{agent_id}/force-reload",
    response_model=DataResponse[AgentResponse],
    name="api.admin.agents.force_reload",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_force_reload_agent(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentResponse]:
    """Make the agent fetch its checks again on its next sync."""
    enrich_span_from_user(principal.user)
    return DataResponse(
        data=await AdminAgentCoreService.act(
            db, agent_id, "force-reload", actor_is_admin=principal.actor_is_admin
        )
    )


# ── The agent's own key ──────────────────────────────────────────────────────

# An agent key reads every one of the agent's checks, credentials included, and
# reports their results: issuing one takes an admin's scopes on both families.
AGENT_KEY_SCOPES = ("agents:admin", "checks:admin")


@router.post(
    "/{agent_id}/key",
    response_model=DataResponse[AgentKey],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.agent_keys.create",
    dependencies=[Depends(require_scopes(*AGENT_KEY_SCOPES))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_generate_agent_key(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentKey]:
    """A first key for an agent with none, shown this once."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminAgentCoreService.generate_key(db, agent_id))


@router.post(
    "/{agent_id}/key/regenerate",
    response_model=DataResponse[AgentKey],
    status_code=status.HTTP_201_CREATED,
    name="api.admin.agent_keys.regenerate",
    dependencies=[Depends(require_scopes(*AGENT_KEY_SCOPES))],
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_regenerate_agent_key(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[AgentKey]:
    """A new key, shown this once; the old one stops working now."""
    enrich_span_from_user(principal.user)
    return DataResponse(data=await AdminAgentCoreService.regenerate_key(db, agent_id))


@router.delete(
    "/{agent_id}/key",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.admin.agent_keys.delete",
)
@limiter.limit(LIMIT, key_func=api_token_rate_limit_key)
async def admin_revoke_agent_key(
    request: Request,
    agent_id: UUID,
    principal: ApiEditor,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Revoke the agent's key and its recovery secret: that install can never
    recover a key, and must register again for an operator to approve."""
    enrich_span_from_user(principal.user)
    await AdminAgentCoreService.revoke_key(db, agent_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
