"""The purge of refused future result ids, however many one agent left.

One agent's refused results become rows of `refused_future_results`, one per
unique id, up to 10,000 a report. The purge forgets those past a day in
bounded batches, each in its own transaction under the app's 5 s statement
timeout, apart from the jobs and audit purge, so neither holds the other back.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from app.background.job_purge import purge_pass
from app.core.datetime_utils import utc_now
from app.db import worker_session
from app.models.mcp_tool_call_model import MCPToolCall
from app.models.refused_future_result_model import RefusedFutureResult
from app.schemas.check_result_schema import CheckResultCreate
from fixtures.agent_reports import agent_report, agent_with_check, send_report
from fixtures.factories import make_agent
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


def _future_result(check_id: UUID, minutes: int) -> CheckResultCreate:
    return CheckResultCreate(
        result_id=str(uuid4()),
        timestamp=utc_now() + timedelta(minutes=minutes),
        success=True,
        latency_ms=1.0,
        check_id=str(check_id),
        display_name="probe",
        check_type="ping",
        target="192.0.2.10",
    )


async def test_one_report_writes_one_row_per_unique_refused_id(
    db: AsyncSession,
) -> None:
    """One agent's single report of 10,000 future-stamped results,
    each with a fresh id, leaves 10,000 rows (the rate an agent can drive)."""
    agent, check_id = await agent_with_check(db, approval_status="active")
    out = await send_report(
        db,
        agent_report(
            agent.id,
            *[_future_result(check_id, 10 + i % 50) for i in range(10_000)],
            ahead=timedelta(0),
        ),
    )
    rows = await db.scalar(
        select(func.count())
        .select_from(RefusedFutureResult)
        .where(RefusedFutureResult.agent_id == agent.id)
    )
    assert out["results_failed"] == 10_000
    assert rows == 10_000


async def _seed(
    worker_db: async_sessionmaker[AsyncSession], expired_ids: int
) -> UUID:
    """An agent with `expired_ids` refused ids from 25 h ago (as its reports
    would have left them), and one MCP call past the 90-day audit window."""
    async with worker_db() as s:
        agent = make_agent(approval_status="active")
        s.add(agent)
        s.add(
            MCPToolCall(
                tool_name="adv594",
                arguments={},
                success=True,
                created_at=utc_now() - timedelta(days=91),
            )
        )
        await s.commit()
        agent_id = agent.id
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 0"))
        await s.execute(
            text(
                "INSERT INTO refused_future_results (agent_id, result_id, refused_at) "
                "SELECT :a, gen_random_uuid(), now() - interval '25 hours' "
                "FROM generate_series(1, :n)"
            ),
            {"a": agent_id, "n": expired_ids},
        )
        await s.commit()
    return agent_id


async def _purge_and_read(
    worker_db: async_sessionmaker[AsyncSession],
) -> tuple[str, str | None, int, int]:
    timeout = ""
    error: str | None = None
    async with worker_session() as db:
        timeout = str(await db.scalar(text("SHOW statement_timeout")))
    try:
        await purge_pass()
    except Exception as exc:  # reported in the assertion, not raised past it
        error = type(exc).__name__ + ": " + str(exc).splitlines()[0][:160]
    async with worker_db() as s:
        ids_left = await s.scalar(
            select(func.count()).select_from(RefusedFutureResult)
        )
        calls_left = await s.scalar(
            select(func.count())
            .select_from(MCPToolCall)
            .where(MCPToolCall.tool_name == "adv594")
        )
    return timeout, error, int(ids_left or 0), int(calls_left or 0)


async def test_the_purge_pass_drops_a_days_old_small_backlog(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(worker_db, 1_000)
    timeout, error, ids_left, calls_left = await _purge_and_read(worker_db)
    assert (error, ids_left, calls_left) == (None, 0, 0), timeout


async def test_one_agents_many_refused_ids_are_all_purged(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """6,000,000 ids: 600 reports of 10,000, one agent's minutes at its
    600/minute limit, are all purged, and the rest of the pass with them."""
    await _seed(worker_db, 6_000_000)
    timeout, error, ids_left, calls_left = await _purge_and_read(worker_db)
    assert (error, ids_left, calls_left) == (None, 0, 0), (
        f"statement_timeout={timeout}; purge error={error}; "
        f"refused ids left={ids_left}; expired MCP calls left={calls_left}"
    )
