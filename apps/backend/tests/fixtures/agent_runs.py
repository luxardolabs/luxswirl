"""An agent whose heartbeats name its runs, and the history the server keeps of them."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.agent_run_model import AgentRun
from app.models.enum_model import AgentRunState, AgentStatus
from app.schemas.agent_run_schema import AgentRunHistory
from app.schemas.agent_schema import AgentHeartbeat
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_run_core_service import AgentRunCoreService
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.factories import make_agent

HOUR = 3600


async def add_agent(db: AsyncSession, **fields: Any) -> Agent:
    """An agent a month old, no run of which is known, last heard an hour ago."""
    agent = make_agent(
        **{
            "agent_run_id": None,
            "heartbeat_interval": 60,
            "created_at": utc_now() - timedelta(days=30),
            "last_seen": utc_now() - timedelta(hours=1),
            **fields,
        }
    )
    db.add(agent)
    await db.flush()
    return agent


async def beat(
    db: AsyncSession, agent: Agent, run: UUID | None, up: int | None = 0, **said: Any
) -> None:
    await AgentCoreService.process_heartbeat(
        db,
        agent.id,
        AgentHeartbeat(
            agent_id=agent.id,
            timestamp=utc_now(),
            agent_run_id=run,
            uptime_seconds=up,
            **said,
        ),
        using_agent_key=True,
        verified_key_hash=agent.api_key_hash,
        verified_secret_hash=None,
    )


async def stop(
    db: AsyncSession, agent: Agent, run: UUID | None, up: int | None = 0
) -> None:
    await beat(db, agent, run, up, status=AgentStatus.OFFLINE, is_shutdown=True)


async def history(db: AsyncSession, agent: Agent, limit: int = 50) -> AgentRunHistory:
    # As another request reads them: the writes are statements of their own.
    for held in list(db.sync_session.identity_map.values()):
        if isinstance(held, AgentRun):
            db.expire(held)
    return await AgentRunCoreService.history(db, agent.id, limit=limit)


async def heard_at(db: AsyncSession, agent: Agent, at: datetime) -> None:
    """As though the agent's last heartbeat had come at `at`."""
    agent.last_seen = at
    await db.flush()


def near(value: datetime | None, expected: datetime) -> bool:
    return value is not None and abs(value - expected) < timedelta(seconds=10)


async def keep(
    db: AsyncSession, agent: Agent, *runs: tuple[AgentRunState, float, float]
) -> None:
    """Runs stored as (how each ended, its start and its end in hours ago)."""
    now = utc_now()
    for state, began, ended in runs:
        going = state == AgentRunState.RUNNING
        db.add(
            AgentRun(
                agent_id=agent.id,
                run_id=uuid4(),
                started_at=now - timedelta(hours=began),
                state=state,
                ended_at=None if going else now - timedelta(hours=ended),
                recorded_at=now - timedelta(hours=began),
            )
        )
    await db.flush()
