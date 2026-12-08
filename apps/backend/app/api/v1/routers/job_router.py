"""
Job router - HTTP endpoints for an agent's own jobs: started, and results.

All business logic is delegated to JobCoreService.
This router only handles HTTP concerns (request/response, status codes, etc.).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AgentOwnedJobId
from app.core.agent_refusals import AgentProtocolRoute
from app.db import get_db
from app.schemas.base_schema import AgentErrorResponse
from app.schemas.envelope_schema import DataResponse
from app.schemas.job_schema import (
    JobResponse,
    JobResultSubmit,
)
from app.services.core.job_api_core_service import JobApiCoreService

router = APIRouter(route_class=AgentProtocolRoute, prefix="/jobs", tags=["Jobs"])


@router.post(
    "/{job_id}/start",
    response_model=DataResponse[JobResponse],
    summary="Report a job started",
    description="Agent reports it has begun running the job (it becomes running)",
    responses={
        404: {"model": AgentErrorResponse, "description": "Job not found"},
    },
    name="api.agent.jobs.start",
)
async def start_job(
    owned: AgentOwnedJobId,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[JobResponse]:
    """Mark the job running, for the agent the job is assigned to."""
    job = await JobApiCoreService.mark_job_started(
        db,
        owned.job_id,
        agent_id=owned.agent_id,
        verified_key_hash=owned.key_hash,
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job not found: {owned.job_id}",
        )
    return DataResponse(data=job)


@router.post(
    "/{job_id}/results",
    response_model=DataResponse[JobResponse],
    summary="Submit job results",
    description="Agent submits job execution results",
    responses={
        404: {"model": AgentErrorResponse, "description": "Job not found"},
    },
    name="api.agent.job_results.create",
)
async def submit_job_results(
    owned: AgentOwnedJobId,
    result_data: JobResultSubmit,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[JobResponse]:
    """Submit job results from the agent the job is assigned to."""
    job = await JobApiCoreService.submit_job_result(
        db,
        owned.job_id,
        result_data,
        agent_id=owned.agent_id,
        verified_key_hash=owned.key_hash,
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job not found: {owned.job_id}",
        )
    return DataResponse(data=job)
