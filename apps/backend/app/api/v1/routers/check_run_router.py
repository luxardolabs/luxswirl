"""
Check run router - an agent takes the runs someone asked for, and answers them.

An agent hears that a run waits in the answer to its report or heartbeat, then asks
here. The server holds the request open for as long as the agent says, so a run asked
for meanwhile is handed over at once.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._caller_gone import caller_gone
from app.api.deps import AgentOwnedCheckRun, AuthenticatedAgentIdNoSession
from app.core.agent_refusals import AgentProtocolRoute
from app.db import get_db
from app.schemas.base_schema import AgentErrorResponse
from app.schemas.check_run_schema import CheckRunAnswer, CheckRunClaim, CheckRunTaken
from app.schemas.envelope_schema import DataResponse
from app.services.core.check_run_core_service import CheckRunCoreService

router = APIRouter(
    route_class=AgentProtocolRoute, prefix="/check-runs", tags=["Check Runs"]
)


@router.post(
    "/claim",
    response_model=DataResponse[CheckRunClaim],
    summary="Take the check runs that wait for an agent",
    responses={
        404: {"model": AgentErrorResponse, "description": "Agent not found"},
    },
    name="api.agent.check_runs.claim",
)
async def claim_check_runs(
    request: Request,
    agent: AuthenticatedAgentIdNoSession,
    limit: Annotated[
        int, Query(ge=1, le=10, description="The most runs the agent has room for")
    ] = 1,
    wait: Annotated[
        int, Query(ge=0, le=25, description="Seconds to wait for one when none waits")
    ] = 0,
) -> DataResponse[CheckRunClaim]:
    """The runs handed over, each once: one whose answer is lost is not sent again. An
    agent that closed its connection while it waited is handed none."""
    async with caller_gone(request) as gone:
        taken = await CheckRunCoreService.claim(
            agent.agent_id, agent.key_hash, limit=limit, wait=wait, gone=gone
        )
    return DataResponse(data=taken)


@router.post(
    "/{run_id}/result",
    response_model=DataResponse[CheckRunTaken],
    summary="Answer a check run",
    responses={
        404: {"model": AgentErrorResponse, "description": "Check run not found"},
    },
    name="api.agent.check_run_results.create",
)
async def answer_check_run(
    owned: AgentOwnedCheckRun,
    answer: CheckRunAnswer,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> DataResponse[CheckRunTaken]:
    """Keep the result of a run, from the agent it was handed to."""
    return DataResponse(
        data=CheckRunTaken(
            taken=await CheckRunCoreService.answer(
                db,
                owned.run_id,
                owned.agent_id,
                answer,
                verified_key_hash=owned.key_hash,
            )
        )
    )
