"""
Artifact router - HTTP endpoints for check artifact operations.

All business logic is delegated to ArtifactCoreService.
This router only handles HTTP concerns.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import UploadingAgentId
from app.core.agent_refusals import AgentProtocolRoute
from app.db import get_db
from app.schemas.base_schema import AgentErrorResponse
from app.schemas.check_artifact_schema import (
    CheckArtifactCreate,
    CheckArtifactResponse,
)
from app.schemas.envelope_schema import DataResponse
from app.services.core.artifact_core_service import ArtifactCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.api.artifact")

router = APIRouter(route_class=AgentProtocolRoute, tags=["Artifacts"])


@router.post(
    "/artifacts",
    response_model=DataResponse[CheckArtifactResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Create artifact",
    description="An agent uploads an artifact (screenshot, trace, etc.) for one of its checks",
    responses={
        401: {"model": AgentErrorResponse, "description": "Not the agent's own key"},
        403: {
            "model": AgentErrorResponse,
            "description": "Agent not approved, or the check is not assigned to it",
        },
        404: {"model": AgentErrorResponse, "description": "Agent or check not found"},
        409: {"model": AgentErrorResponse, "description": "The check is being deleted"},
    },
    name="api.agent.artifacts.create",
)
async def create_artifact(
    artifact: CheckArtifactCreate,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    agent: UploadingAgentId,
) -> DataResponse[CheckArtifactResponse]:
    """
    Create a new check artifact.

    Called by agents after executing synthetic checks to upload screenshots,
    traces, and other binary artifacts. Only the agent's own key is accepted
    (`UploadingAgentId`), and only for a check assigned to that agent.
    """
    return DataResponse(
        data=await ArtifactCoreService.create_artifact(
            db, agent.agent_id, artifact, verified_key_hash=agent.key_hash
        )
    )
