"""Agent reports as the clock-lead and lost-results tests send them.

A report built with `agent_report` carries the agent's clock `ahead` of the
server's (or none), and `send_report` processes it as its own request would,
with the agent loaded fresh. `statements_run` lists the SQL a report runs, for
the tests that hold a healthy agent to no extra statement.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.check_result_core_service import CheckResultCoreService
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fixtures.factories import make_agent, make_check


def check_result(check_id: UUID, at: datetime) -> CheckResultCreate:
    """A successful ping result of `check_id`, stamped `at`."""
    return CheckResultCreate(
        timestamp=at,
        success=True,
        latency_ms=5.0,
        check_id=str(check_id),
        display_name="probe",
        check_type="ping",
        target="192.0.2.10",
    )


def agent_report(
    agent_id: UUID, *results: CheckResultCreate, ahead: timedelta | None
) -> AgentReportRequest:
    """A report sent by a clock `ahead` of the server's (None: no clock)."""
    sent_at = None if ahead is None else utc_now() + ahead
    return AgentReportRequest(agent_id=agent_id, timestamp=sent_at, checks=list(results))


async def send_report(
    db: AsyncSession,
    report: AgentReportRequest,
    *,
    verified_key_hash: str | None = None,
) -> dict[str, Any]:
    """One report as its own request sees the agent: loaded fresh."""
    db.expire_all()
    return await CheckResultCoreService.process_agent_report(
        db, report, verified_key_hash=verified_key_hash
    )


async def stored_clock_lead(db: AsyncSession, agent_id: UUID) -> int | None:
    """The agent row's `clock_ahead_seconds` as stored now."""
    lead: int | None = (
        await db.execute(
            select(Agent.clock_ahead_seconds)
            .where(Agent.id == agent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return lead


async def agent_with_check(db: AsyncSession, **agent_kw: Any) -> tuple[Agent, UUID]:
    """An agent made with `agent_kw`, and the id of a check of its own."""
    agent = make_agent(**agent_kw)
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    return agent, check.id


async def seed_agent_with_checks(
    worker_db: async_sessionmaker[AsyncSession],
) -> tuple[UUID, UUID, UUID]:
    """A committed active agent with two checks, today's chunk warmed so no
    chunk creation lock enters a race: the agent's and the checks' ids."""
    async with worker_db() as s:
        agent = make_agent(approval_status="active")
        s.add(agent)
        await s.flush()
        c1 = make_check(agent_id=agent.id, id=uuid4(), display_name="c1")
        c2 = make_check(agent_id=agent.id, id=uuid4(), display_name="c2")
        s.add_all([c1, c2])
        await s.commit()
        aid, i1, i2 = agent.id, c1.id, c2.id
    async with worker_db() as s:
        await CheckResultCoreService.process_agent_report(
            s,
            agent_report(
                aid, check_result(i1, utc_now() - timedelta(minutes=10)), ahead=None
            ),
            verified_key_hash=None,
        )
        await s.commit()
    return aid, i1, i2


async def statements_run(db: AsyncSession, report: AgentReportRequest) -> list[str]:
    """The SQL statements processing `report` runs, whitespace folded, but for the
    note of the key's use, which every report sent with a key makes."""
    connection = (await db.connection()).sync_connection
    assert connection is not None
    seen: list[str] = []

    def count(*args: Any) -> None:
        seen.append(" ".join(str(args[2]).split()))

    event.listen(connection, "before_cursor_execute", count)
    try:
        await send_report(db, report)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    return [s for s in seen if not s.startswith("UPDATE agents SET api_key_last_used=")]


def agent_row_writes(statements: list[str]) -> int:
    """How many of `statements` write the agents table."""
    return sum(1 for s in statements if s.startswith("UPDATE agents"))
