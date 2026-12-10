"""Results a report refuses as stamped ahead are counted, apart from the clock.

A result stamped more than `RESULT_CLOCK_TOLERANCE` past the server's clock is
refused and lost. Every such result adds to the agent's `future_refused_count`
and sets `last_future_refusal_at`, in a plain write that is never skipped, run
last in the report after its admission read, so a right clock's lost backlog
shows (a red "N results lost (stamped ahead)" for a day) whatever the clock
badge says, and the next report, a replay pass or a busy row never clears or
loses it. The clock state follows the report's own lead alone.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import AuthenticationException
from app.crud.agent_crud import AgentCRUD
from app.models.agent_model import Agent
from app.services.core.admin_agent_core_service import AdminAgentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.agent_reports import (
    agent_report,
    agent_with_check,
    check_result,
    seed_agent_with_checks,
    send_report,
    statements_run,
    stored_clock_lead,
)
from fixtures.factories import make_agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


# -- Results refused as stamped ahead are counted, apart from the clock --------


async def _refusals(db: AsyncSession, agent_id: UUID) -> tuple[int, datetime | None]:
    row = (
        await db.execute(
            select(Agent.future_refused_count, Agent.last_future_refusal_at)
            .where(Agent.id == agent_id)
            .execution_options(populate_existing=True)
        )
    ).one()
    return row[0], row[1]


async def test_a_right_clocks_refused_backlog_is_counted_and_leaves_the_clock(
    db: AsyncSession,
) -> None:
    """A right clock replaying a backlog stamped 10 min ahead loses it: the
    loss is counted, and the clock, right, shows no badge."""
    agent, check_id = await agent_with_check(db, approval_status="active")
    before = utc_now()

    out = await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            ahead=timedelta(0),
        ),
    )

    assert out["results_failed"] == 1
    count, at = await _refusals(db, agent.id)
    assert count == 1 and at is not None and at >= before
    assert await stored_clock_lead(db, agent.id) is None


async def test_the_count_adds_every_refused_result_and_no_stored_one(
    db: AsyncSession,
) -> None:
    agent, check_id = await agent_with_check(db, approval_status="active")

    out = await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            check_result(check_id, utc_now() + timedelta(minutes=11)),
            check_result(check_id, utc_now()),
            ahead=timedelta(0),
        ),
    )
    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=12)),
            ahead=timedelta(0),
        ),
    )

    assert out["results_failed"] == 2
    assert (await _refusals(db, agent.id))[0] == 3


async def test_the_next_report_leaves_the_count(db: AsyncSession) -> None:
    """The very next report, refusing nothing, does not clear the loss."""
    agent, check_id = await agent_with_check(db, approval_status="active")
    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            ahead=timedelta(0),
        ),
    )
    counted = await _refusals(db, agent.id)

    await send_report(
        db,
        agent_report(agent.id, check_result(check_id, utc_now()), ahead=timedelta(0)),
    )

    assert await _refusals(db, agent.id) == counted


async def test_a_replay_pass_keeps_its_own_count(db: AsyncSession) -> None:
    """A FAST (2 min) agent replays a backlog stamped while it ran 10 min fast
    in two POSTs: the first's results are refused and counted, the second's
    are stored; the count stands, and the clock stays FAST."""
    agent, check_id = await agent_with_check(
        db, approval_status="active", clock_ahead_seconds=120, clock_ahead_at=utc_now()
    )
    two = timedelta(minutes=2)
    first = await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            ahead=two,
        ),
    )
    second = await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() - timedelta(minutes=1)),
            ahead=two,
        ),
    )

    assert (first["results_failed"], second["results_failed"]) == (1, 0)
    assert (await _refusals(db, agent.id))[0] == 1
    assert await stored_clock_lead(db, agent.id) == 120


async def test_a_refusal_does_not_move_the_clock_state(db: AsyncSession) -> None:
    """The clock badge follows the report's own lead alone: a FAST (120 s)
    agent whose replayed results are refused stays FAST."""
    agent, check_id = await agent_with_check(
        db, approval_status="active", clock_ahead_seconds=120, clock_ahead_at=utc_now()
    )

    statements = await statements_run(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(seconds=400)),
            ahead=timedelta(seconds=120),
        ),
    )

    assert await stored_clock_lead(db, agent.id) == 120
    writes = [s for s in statements if s.startswith("UPDATE agents")]
    assert len(writes) == 1 and "future_refused_count" in writes[0], writes
    assert "clock_ahead_seconds" not in writes[0]


async def test_a_report_refusing_nothing_writes_no_count(db: AsyncSession) -> None:
    agent, check_id = await agent_with_check(db, approval_status="active")

    statements = await statements_run(
        db,
        agent_report(agent.id, check_result(check_id, utc_now()), ahead=timedelta(0)),
    )

    assert not [s for s in statements if s.startswith("UPDATE agents")]
    assert await _refusals(db, agent.id) == (0, None)


async def test_a_changed_key_refuses_a_report_whose_results_are_all_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count is an agent-row write: judged on the row first."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent, check_id = await agent_with_check(
        db, approval_status="active", api_key_hash="current-hash"
    )

    with pytest.raises(AuthenticationException):
        await send_report(
            db,
            agent_report(
                agent.id,
                check_result(check_id, utc_now() + timedelta(minutes=10)),
                ahead=timedelta(0),
            ),
            verified_key_hash="stale-hash",
        )
    assert await _refusals(db, agent.id) == (0, None)


async def test_the_admin_api_shows_the_lost_results(db: AsyncSession) -> None:
    at = utc_now()
    agent = make_agent(future_refused_count=7, last_future_refusal_at=at)
    db.add(agent)
    await db.flush()

    shown = await AdminAgentCoreService.get_agent(db, agent.id)

    assert (shown.future_refused_count, shown.last_future_refusal_at) == (7, at)


async def test_a_refusal_waits_briefly_for_a_held_heartbeat_and_is_counted(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """The count is a plain write: a heartbeat holding the agent row (FOR NO
    KEY UPDATE) delays it until the heartbeat commits, and it is never
    skipped, so a right clock's refused results are counted though the row
    was busy, and its next report leaves the count."""
    aid, c1, _ = await seed_agent_with_checks(worker_db)
    async with worker_db() as holder:
        await AgentCRUD.lock_without_key(holder, aid)
        async with worker_db() as s:
            report = asyncio.create_task(
                CheckResultCoreService.process_agent_report(
                    s,
                    agent_report(
                        aid,
                        check_result(c1, utc_now() + timedelta(minutes=10)),
                        ahead=timedelta(0),
                    ),
                    verified_key_hash=None,
                )
            )
            await asyncio.sleep(0.5)
            assert not report.done()  # waiting on the heartbeat
            started = time.monotonic()
            await holder.commit()
            out = await asyncio.wait_for(report, 3)
            waited_after_release = time.monotonic() - started
            await s.commit()
    assert out["results_failed"] == 1
    assert waited_after_release < 1.0

    async with worker_db() as s:
        await CheckResultCoreService.process_agent_report(
            s,
            agent_report(aid, check_result(c1, utc_now()), ahead=timedelta(0)),
            verified_key_hash=None,
        )
        await s.commit()
    async with worker_db() as s:
        assert (await _refusals(s, aid))[0] == 1


async def test_a_refusal_beside_a_heartbeat_and_a_queued_pause_never_deadlocks(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """The report holds the agent row FOR KEY SHARE (its admission), a
    heartbeat holds it FOR NO KEY UPDATE, and an operator's pause queues FOR
    UPDATE behind both before the report's count is written: the report, a
    locker already, waits for the heartbeat alone, never behind the queued
    pause, so all three finish."""
    aid, c1, _ = await seed_agent_with_checks(worker_db)
    admitted = asyncio.Event()
    original = AgentCoreService.require_still_admitted

    async def admit_then_signal(
        db: AsyncSession, agent_id: UUID, verified_key_hash: str | None
    ) -> None:
        await original(db, agent_id, verified_key_hash)
        admitted.set()

    outcomes: list[str] = []

    async def report() -> None:
        async with worker_db() as s:
            try:
                await CheckResultCoreService.process_agent_report(
                    s,
                    agent_report(
                        aid,
                        check_result(c1, utc_now() + timedelta(minutes=10)),
                        ahead=timedelta(0),
                    ),
                    verified_key_hash=None,
                )
                await s.commit()
                outcomes.append("report: ok")
            except Exception as e:
                await s.rollback()
                outcomes.append(f"report: {type(e).__name__}")

    async def pause() -> None:
        async with worker_db() as s:
            try:
                await AgentCoreService.pause_agent(s, aid, reason="maintenance")
                await s.commit()
                outcomes.append("pause: ok")
            except Exception as e:
                await s.rollback()
                outcomes.append(f"pause: {type(e).__name__}")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(
            AgentCoreService, "require_still_admitted", staticmethod(admit_then_signal)
        )
        async with worker_db() as heartbeat:
            await AgentCRUD.lock_without_key(heartbeat, aid)
            reporting = asyncio.create_task(report())
            await asyncio.wait_for(admitted.wait(), 5)
            pausing = asyncio.create_task(pause())
            await asyncio.sleep(2.0)  # past deadlock_timeout (1 s)
            await heartbeat.commit()
            await asyncio.wait_for(asyncio.gather(reporting, pausing), 10)

    assert sorted(outcomes) == ["pause: ok", "report: ok"], outcomes
    async with worker_db() as s:
        assert (await _refusals(s, aid))[0] == 1
