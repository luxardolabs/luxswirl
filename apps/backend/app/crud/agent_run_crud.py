"""
Agent run CRUD - the history of each agent's runs.
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    delete,
    func,
    literal,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_model import Agent
from app.models.agent_run_model import AgentRun
from app.models.enum_model import AgentApprovalStatus, AgentRunState, AgentStatus
from app.schemas.agent_run_schema import RUNS_KEPT

# When the process an agent's row speaks of started: its last heartbeat less the uptime
# that gave, but no earlier than the agent, since an uptime can be wrong.
_ROWS_RUN_BEGAN = func.greatest(
    Agent.created_at,
    Agent.last_seen
    - func.make_interval(0, 0, 0, 0, 0, 0, func.coalesce(Agent.uptime_seconds, 0)),
)
_STOPPING = Agent.status == AgentStatus.OFFLINE
# `liveness.refused`, as a statement asks it.
_HELD_OUT = or_(
    Agent.approval_status.not_in(
        (AgentApprovalStatus.ACTIVE, AgentApprovalStatus.PENDING)
    ),
    and_(Agent.api_key_hash.is_(None), Agent.recovery_secret_voided_at.is_not(None)),
)
_A_UUID = "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"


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
    async def record_unrecorded(db: AsyncSession, now: datetime) -> None:
        """Record, as going on, the run each agent's row names and no row here has; not
        one that said it was stopping."""
        await db.execute(
            pg_insert(AgentRun)
            .from_select(
                ["agent_id", "run_id", "started_at", "state", "recorded_at"],
                select(
                    Agent.id,
                    cast(Agent.agent_run_id, AgentRun.run_id.type),
                    _ROWS_RUN_BEGAN,
                    literal(AgentRunState.RUNNING.value),
                    literal(now),
                ).where(
                    Agent.agent_run_id.regexp_match(_A_UUID),
                    not_(_STOPPING),
                ),
            )
            .on_conflict_do_nothing()
        )

    @staticmethod
    async def end_unfollowed(db: AsyncSession) -> None:
        """End each run recorded as going on that its agent's row says is over: it said
        that it was stopping, another run took its place, or the agent is held out."""
        same_run = cast(AgentRun.run_id, String) == func.coalesce(
            Agent.agent_run_id, ""
        )
        await db.execute(
            update(AgentRun)
            .where(
                AgentRun.agent_id == Agent.id,
                AgentRun.state == AgentRunState.RUNNING,
                or_(not_(same_run), _STOPPING, _HELD_OUT),
            )
            .values(
                state=case(
                    (and_(same_run, _STOPPING), AgentRunState.STOPPED.value),
                    else_=AgentRunState.UNKNOWN.value,
                ),
                ended_at=case(
                    (same_run, Agent.last_seen),
                    else_=func.greatest(AgentRun.started_at, _ROWS_RUN_BEGAN),
                ),
            )
            .execution_options(synchronize_session=False)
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
        """Every run kept of the agent, the one heard of last first: a start is told
        from the agent's own uptime, which can be wrong."""
        result = await db.execute(
            select(AgentRun)
            .where(AgentRun.agent_id == agent_id)
            .order_by(AgentRun.recorded_at.desc(), AgentRun.run_id)
            .limit(RUNS_KEPT)
        )
        return result.scalars().all()
