"""
Agent run core service - an agent's runs, and how each ended.

The rows are written as the agent starts and stops (`record_run`) and as it is held out
(`hold_run`). One that says a run goes on is judged here by the agent's own liveness, so
an agent that fell silent reads so at once, and as running again when the same run is
heard.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.liveness import agent_offline
from app.core.telemetry import spanned
from app.crud.agent_run_crud import AgentRunCRUD
from app.models.agent_model import Agent
from app.models.agent_run_model import AgentRun
from app.models.enum_model import AgentRunState
from app.schemas.agent_run_schema import AgentRunHistory, AgentRunResponse
from app.services.core.agent_core_service import AgentCoreService


def _as_of(run: AgentRun, agent: Agent, now: datetime) -> AgentRunResponse:
    """The run as it stands by `now`."""
    state, ended_at = run.state or AgentRunState.UNKNOWN, run.ended_at
    if state == AgentRunState.RUNNING and agent_offline(agent, now):
        state, ended_at = AgentRunState.SILENT, agent.last_seen
    lasted = (ended_at or now) - run.started_at
    return AgentRunResponse(
        run_id=run.run_id,
        started_at=run.started_at,
        state=state,
        ended_at=ended_at,
        uptime_seconds=max(0, int(lasted.total_seconds())),
    )


class AgentRunCoreService:
    """The history of an agent's runs."""

    @staticmethod
    @spanned()
    async def settle_at_start(db: AsyncSession) -> None:
        """At a start: a release that keeps no runs went on hearing the agents after the
        migration recorded the one each was in. Record each agent's run as its row has
        it now, and end those that are over."""
        await AgentRunCRUD.record_unrecorded(db, utc_now())
        await AgentRunCRUD.end_unfollowed(db)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def history(
        db: AsyncSession, agent_id: UUID, *, limit: int
    ) -> AgentRunHistory:
        """The agent's newest `limit` runs, with the figures of every run kept.

        Raises:
            AgentNotFoundException: No agent has the id.
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        now = utc_now()
        runs = [
            _as_of(run, agent, now)
            for run in await AgentRunCRUD.list_for_agent(db, agent_id)
        ]
        stopped = sum(run.state == AgentRunState.STOPPED for run in runs)
        lasted = [
            run.uptime_seconds
            for run in runs
            if run.state in (AgentRunState.STOPPED, AgentRunState.SILENT)
        ]
        return AgentRunHistory(
            runs=runs[:limit],
            runs_kept=len(runs),
            stopped_cleanly=stopped,
            went_silent=len(lasted) - stopped,
            clean_stop_percent=round(stopped / len(lasted) * 100, 1)
            if lasted
            else None,
            average_uptime_seconds=sum(lasted) // len(lasted) if lasted else None,
        )
