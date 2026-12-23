"""
Check router - HTTP endpoints for check operations.

All business logic is delegated to CheckCoreService.
This router only handles HTTP concerns.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedAgentId
from app.core.agent_refusals import AgentProtocolRoute
from app.db import get_db
from app.schemas.agent_schema import AgentFeatures
from app.schemas.base_schema import AgentErrorResponse
from app.schemas.check_schema import CheckListResponse
from app.schemas.envelope_schema import DataResponse
from app.services.core.check_api_core_service import CheckApiCoreService
from app.shared.logger import get_logger

# Agent-facing router (agents call these)
router = APIRouter(route_class=AgentProtocolRoute, tags=["Checks"])


logger = get_logger("luxswirl.api.checks")


@router.get(
    "/checks",
    response_model=DataResponse[CheckListResponse],
    summary="List checks for an agent",
    description="Get all checks configured for a specific agent",
    responses={
        404: {"model": AgentErrorResponse, "description": "Agent not found"},
    },
    name="api.agent.checks.index",
)
async def list_checks(
    agent: AuthenticatedAgentId,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    features: Annotated[
        AgentFeatures | None,
        Query(description="What the agent can do that not every agent can"),
    ] = None,
) -> DataResponse[CheckListResponse]:
    """
    List all checks for an agent.

    Returns checks based on assignment mode:
    - MANUAL: Checks explicitly assigned to this agent
    - REPLICATE: Checks that match this agent's tags (runs on ALL matching agents)
    - DISTRIBUTE: Checks assigned via hash (runs on ONE agent from matching pool)

    The agent authenticates with its own key and must be approved
    (`AuthenticatedAgentId`).
    """
    return DataResponse(
        data=await CheckApiCoreService.check_list_for_agent(
            db,
            agent.agent_id,
            verified_key_hash=agent.key_hash,
            features=features or (),
        )
    )
