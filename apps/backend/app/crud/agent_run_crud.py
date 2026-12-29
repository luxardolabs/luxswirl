"""
Agent run CRUD - the history of each agent's runs.
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run_model import AgentRun
from app.models.enum_model import AgentRunState
from app.schemas.agent_run_schema import RUNS_KEPT


class AgentRunCRUD:
    """Database operations for AgentRun."""

    @staticmethod
    async def end_running(
        db: AsyncSession, agent_id: UUID, state: AgentRunState, ended_at: datetime
    ) -> None:
        """End the agent's run that is recorded as going on, if any."""
        await db.execute(
            update(AgentRun)
            .where(
                AgentRun.agent_id == agent_id,
                AgentRun.state == AgentRunState.RUNNING,
            )
            .values(state=state, ended_at=ended_at)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def record(
        db: AsyncSession,
        *,
        agent_id: UUID,
        run_id: UUID,
        started_at: datetime,
        stopped_at: datetime | None,
        now: datetime,
    ) -> None:
        """Record the run as going on, or as stopped at `stopped_at`. One recorded
        before goes on in its own row, unless it had said that it was stopping: that is
        its end, whatever is heard of it later."""
        state = AgentRunState.RUNNING if stopped_at is None else AgentRunState.STOPPED
        await db.execute(
            pg_insert(AgentRun)
            .values(
                agent_id=agent_id,
                run_id=run_id,
                started_at=started_at,
                state=state,
                ended_at=stopped_at,
                recorded_at=now,
            )
            .on_conflict_do_update(
                index_elements=[AgentRun.agent_id, AgentRun.run_id],
                set_={"state": state, "ended_at": stopped_at},
                where=AgentRun.state != AgentRunState.STOPPED,
            )
        )

    @staticmethod
    async def keep_newest(db: AsyncSession, agent_id: UUID, count: int) -> None:
        """Delete the agent's runs past the `count` heard of last."""
        past = (
            select(AgentRun.run_id)
            .where(AgentRun.agent_id == agent_id)
            .order_by(AgentRun.recorded_at.desc(), AgentRun.run_id)
            .offset(count)
        )
        await db.execute(
            delete(AgentRun)
            .where(AgentRun.agent_id == agent_id, AgentRun.run_id.in_(past))
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def list_for_agent(db: AsyncSession, agent_id: UUID) -> Sequence[AgentRun]:
        """Every run kept of the agent, the one that started last first."""
        result = await db.execute(
            select(AgentRun)
            .where(AgentRun.agent_id == agent_id)
            .order_by(AgentRun.started_at.desc(), AgentRun.run_id)
            .limit(RUNS_KEPT)
        )
        return result.scalars().all()
