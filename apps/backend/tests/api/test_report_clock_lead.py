"""How a report keeps, or clears, how far ahead its agent's clock is.

A report refuses a result stamped more than `RESULT_CLOCK_TOLERANCE` past the
server's clock, and the agent row keeps the newest such result's lead
(`clock_ahead_seconds`, `clock_ahead_at`). These hold the edges of that write:
it is judged on the agent's row like every other agent write, only a result
newer than the recorded lead and near the server's clock clears it, a refusal never overwrites newer
evidence, and a busy agent row never holds the report up.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import AuthenticationException, AuthorizationException
from app.crud.agent_crud import AgentCRUD
from app.models.agent_model import Agent
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

FAST = timedelta(minutes=30)


def _result(check_id: UUID, at: datetime) -> CheckResultCreate:
    return CheckResultCreate(
        timestamp=at,
        success=True,
        latency_ms=5.0,
        check_id=str(check_id),
        display_name="probe",
        check_type="ping",
        target="192.0.2.10",
    )


def _report(agent_id: UUID, *results: CheckResultCreate) -> AgentReportRequest:
    return AgentReportRequest(agent_id=agent_id, checks=list(results))


async def _send(
    db: AsyncSession, report: AgentReportRequest, *, verified_key_hash: str | None
) -> dict[str, Any]:
    """One report as its own request sees the agent: loaded fresh."""
    db.expire_all()
    return await CheckResultCoreService.process_agent_report(
        db, report, verified_key_hash=verified_key_hash
    )


async def _lead(db: AsyncSession, agent_id: UUID) -> int | None:
    lead: int | None = (
        await db.execute(
            select(Agent.clock_ahead_seconds)
            .where(Agent.id == agent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return lead


async def _agent_with_check(db: AsyncSession, **agent_kw: Any) -> tuple[Agent, UUID]:
    agent = make_agent(**agent_kw)
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    return agent, check.id


# -- Judged on the agent's row before it is written --------------------------


async def test_a_changed_key_refuses_a_report_whose_every_result_is_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A regenerate or revoke that landed while the report was in flight
    refuses it 401, and the lead is not written, even with nothing stored."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent, check_id = await _agent_with_check(
        db, approval_status="active", api_key_hash="current-hash"
    )

    with pytest.raises(AuthenticationException):
        await _send(
            db,
            _report(agent.id, _result(check_id, utc_now() + FAST)),
            verified_key_hash="stale-hash",
        )
    assert await _lead(db, agent.id) is None


async def test_an_agent_out_of_active_refuses_a_report_whose_every_result_is_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent, check_id = await _agent_with_check(
        db, approval_status="paused", api_key_hash="h"
    )

    with pytest.raises(AuthorizationException):
        await _send(
            db,
            _report(agent.id, _result(check_id, utc_now() + FAST)),
            verified_key_hash="h",
        )
    assert await _lead(db, agent.id) is None


async def test_a_changed_key_refuses_a_report_with_a_stored_result(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the same refusal for a report that stores a result."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent, check_id = await _agent_with_check(
        db, approval_status="active", api_key_hash="current-hash"
    )
    with pytest.raises(AuthenticationException):
        await _send(
            db,
            _report(
                agent.id,
                _result(check_id, utc_now()),
                _result(check_id, utc_now() + FAST),
            ),
            verified_key_hash="stale-hash",
        )


# -- Only a result newer than the lead clears it -----------------------------


async def test_a_replayed_backlog_leaves_the_lead_while_the_clock_is_fast(
    db: AsyncSession,
) -> None:
    """A batch the agent stored an hour ago and replays now is in the past
    whatever its clock says: no evidence the clock is right, so the badge does
    not flap off and on."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + FAST)),
        verified_key_hash=None,
    )
    assert await _lead(db, agent.id) is not None

    out = await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() - timedelta(hours=1))),
        verified_key_hash=None,
    )

    assert out["results_processed"] == 1
    assert await _lead(db, agent.id) is not None


async def test_a_report_that_inserts_nothing_leaves_the_lead(
    db: AsyncSession,
) -> None:
    """A result already stored (the replay of a report whose answer was lost)
    is kept but inserts nothing, so it says nothing new about the clock."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    stored_before = utc_now() - timedelta(hours=1)
    await _send(
        db, _report(agent.id, _result(check_id, stored_before)), verified_key_hash=None
    )
    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + FAST)),
        verified_key_hash=None,
    )
    assert await _lead(db, agent.id) is not None

    await _send(
        db, _report(agent.id, _result(check_id, stored_before)), verified_key_hash=None
    )

    assert await _lead(db, agent.id) is not None


async def test_a_fresh_accepted_result_clears_the_lead(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + FAST)),
        verified_key_hash=None,
    )

    await _send(
        db, _report(agent.id, _result(check_id, utc_now())), verified_key_hash=None
    )

    assert await _lead(db, agent.id) is None


async def test_a_delayed_batch_from_a_still_fast_clock_leaves_the_lead(
    db: AsyncSession,
) -> None:
    """The clock is 6 min fast and stays so. A batch it stamped after the
    lead was seen arrives 2 min late, so it lands only 4 min ahead: within
    the tolerance and stored, but still minutes ahead of the server, so it is
    no evidence the clock was fixed."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    skew = timedelta(minutes=6)
    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + skew)),
        verified_key_hash=None,
    )
    assert await _lead(db, agent.id) is not None

    out = await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + skew - timedelta(minutes=2))),
        verified_key_hash=None,
    )

    assert out["results_processed"] == 1
    assert await _lead(db, agent.id) is not None


async def test_a_clock_corrected_to_30_seconds_fast_clears_the_lead(
    db: AsyncSession,
) -> None:
    """A clock within `CLOCK_FIXED_MARGIN` of the server's counts as fixed,
    though it is not exact."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + FAST)),
        verified_key_hash=None,
    )

    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + timedelta(seconds=30))),
        verified_key_hash=None,
    )

    assert await _lead(db, agent.id) is None


async def test_a_lead_from_the_year_9999_fits(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    far = datetime.fromisoformat("9999-12-31T23:59:59+00:00")

    out = await _send(
        db, _report(agent.id, _result(check_id, far)), verified_key_hash=None
    )

    assert out["results_failed"] == 1
    assert (await _lead(db, agent.id) or 0) > 2.4e11


# -- Concurrent reports (real commits) ---------------------------------------


async def _seed(
    worker_db: async_sessionmaker[AsyncSession],
) -> tuple[UUID, UUID, UUID]:
    async with worker_db() as s:
        agent = make_agent(approval_status="active")
        s.add(agent)
        await s.flush()
        c1 = make_check(agent_id=agent.id, id=uuid4(), display_name="c1")
        c2 = make_check(agent_id=agent.id, id=uuid4(), display_name="c2")
        s.add_all([c1, c2])
        await s.commit()
        aid, i1, i2 = agent.id, c1.id, c2.id
    # Warm today's chunk, so no chunk creation lock enters a race.
    async with worker_db() as s:
        await CheckResultCoreService.process_agent_report(
            s,
            _report(aid, _result(i1, utc_now() - timedelta(minutes=10))),
            verified_key_hash=None,
        )
        await s.commit()
    return aid, i1, i2


async def _race_with_pause(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    *,
    fast: bool,
) -> list[str]:
    """Two reports of one agent both hold its row FOR KEY SHARE; an
    operator's pause queues FOR UPDATE behind them; then each report reaches
    the agent row's clock write."""
    aid, c1, c2 = await _seed(worker_db)
    arrived = {c1: asyncio.Event(), c2: asyncio.Event()}
    release = {c1: asyncio.Event(), c2: asyncio.Event()}
    original = AlertDecisionCoreService.queue_report_results

    async def gated(db: AsyncSession, keys: list[tuple[UUID, datetime]]) -> None:
        cid = keys[0][0]
        arrived[cid].set()
        await release[cid].wait()
        await original(db, keys)

    monkeypatch.setattr(
        AlertDecisionCoreService, "queue_report_results", staticmethod(gated)
    )
    outcomes: list[str] = []

    async def report(cid: UUID, commit_after: asyncio.Event | None) -> None:
        second = (
            _result(cid, utc_now() + FAST + timedelta(minutes=1))
            if fast
            else _result(cid, utc_now() - timedelta(seconds=30))
        )
        name = "R1" if cid == c1 else "R2"
        async with worker_db() as s:
            try:
                await CheckResultCoreService.process_agent_report(
                    s,
                    _report(aid, _result(cid, utc_now()), second),
                    verified_key_hash=None,
                )
                if commit_after is not None:
                    await commit_after.wait()
                await s.commit()
                outcomes.append(f"report {name}: ok")
            except Exception as e:
                await s.rollback()
                outcomes.append(f"report {name}: {type(e).__name__}")

    async def pause() -> None:
        async with worker_db() as s:
            try:
                await AgentCoreService.pause_agent(s, aid, reason="maintenance")
                await s.commit()
                outcomes.append("pause: ok")
            except Exception as e:
                await s.rollback()
                outcomes.append(f"pause: {type(e).__name__}")

    r1_commit = asyncio.Event()
    t1 = asyncio.create_task(report(c1, r1_commit))
    t2 = asyncio.create_task(report(c2, None))
    await asyncio.wait_for(arrived[c1].wait(), 5)
    await asyncio.wait_for(arrived[c2].wait(), 5)
    tp = asyncio.create_task(pause())
    await asyncio.sleep(0.5)  # the pause is queued FOR UPDATE
    release[c1].set()
    await asyncio.sleep(0.5)  # R1 has reached its clock write, not committed
    release[c2].set()
    await asyncio.sleep(2.0)  # past deadlock_timeout (1 s)
    r1_commit.set()
    await asyncio.wait_for(asyncio.gather(t1, t2, tp), 15)
    return outcomes


async def test_two_fast_reports_and_a_pause_finish_without_deadlock(
    worker_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = await _race_with_pause(worker_db, monkeypatch, fast=True)
    assert all(o.endswith(": ok") for o in outcomes), outcomes


async def test_two_good_reports_and_a_pause_finish_without_deadlock(
    worker_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = await _race_with_pause(worker_db, monkeypatch, fast=False)
    assert all(o.endswith(": ok") for o in outcomes), outcomes


async def test_a_busy_agent_row_never_holds_up_a_refused_report(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """Another transaction holds the agent's row for a write (a heartbeat's
    FOR NO KEY UPDATE, which the report's FOR KEY SHARE admission read does
    not wait for). The report's clock write skips the busy row instead of
    waiting toward the statement timeout; the next report records it."""
    aid, c1, _ = await _seed(worker_db)
    async with worker_db() as holder:
        await AgentCRUD.lock_without_key(holder, aid)
        async with worker_db() as s:
            out = await asyncio.wait_for(
                CheckResultCoreService.process_agent_report(
                    s,
                    _report(aid, _result(c1, utc_now() + FAST)),
                    verified_key_hash=None,
                ),
                3,
            )
            await s.commit()
        await holder.rollback()
    assert out["results_failed"] == 1

    async with worker_db() as s:
        await CheckResultCoreService.process_agent_report(
            s, _report(aid, _result(c1, utc_now() + FAST)), verified_key_hash=None
        )
        await s.commit()
    async with worker_db() as s:
        assert await _lead(s, aid) is not None


async def test_a_refusal_never_overwrites_a_newer_lead(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """A report that read the clock first but writes its lead last does not
    set the lead back to an older observation."""
    aid, c1, _ = await _seed(worker_db)
    newer = utc_now()
    async with worker_db() as s:
        assert await AgentCRUD.record_clock_ahead(s, aid, 900, newer)
        await s.commit()
    async with worker_db() as s:
        assert not await AgentCRUD.record_clock_ahead(
            s, aid, 400, newer - timedelta(seconds=5)
        )
        await s.commit()
    async with worker_db() as s:
        assert await _lead(s, aid) == 900


async def test_a_good_report_beside_an_uncommitted_fast_one_is_cleared_by_the_next(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """A good report whose clock write meets a fast report's uncommitted one
    skips it rather than wait (the busy-row rule), so the lead the fast
    report commits stands until the agent's next good report, which clears
    it: the badge is at most one report late, never stuck."""
    aid, c1, c2 = await _seed(worker_db)
    async with worker_db() as s_fast:
        await CheckResultCoreService.process_agent_report(
            s_fast,
            _report(aid, _result(c1, utc_now() + FAST)),
            verified_key_hash=None,
        )
        async with worker_db() as s_good:
            out = await asyncio.wait_for(
                CheckResultCoreService.process_agent_report(
                    s_good, _report(aid, _result(c2, utc_now())), verified_key_hash=None
                ),
                3,
            )
            assert out["results_processed"] == 1
            await s_good.commit()
        await s_fast.commit()

    async with worker_db() as s:
        await CheckResultCoreService.process_agent_report(
            s, _report(aid, _result(c2, utc_now())), verified_key_hash=None
        )
        await s.commit()
    async with worker_db() as s:
        assert await _lead(s, aid) is None


async def test_a_refusal_seen_at_the_same_instant_overwrites(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    aid, _, _ = await _seed(worker_db)
    at = utc_now()
    async with worker_db() as s:
        assert await AgentCRUD.record_clock_ahead(s, aid, 900, at)
        await s.commit()
    async with worker_db() as s:
        assert await AgentCRUD.record_clock_ahead(s, aid, 400, at)
        await s.commit()
    async with worker_db() as s:
        assert await _lead(s, aid) == 400


async def test_a_clear_needs_a_result_strictly_after_the_lead(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """With no lead a clear writes nothing; a result stamped at the very
    instant the lead was seen leaves it; one a microsecond later clears it."""
    aid, _, _ = await _seed(worker_db)
    at = utc_now()
    async with worker_db() as s:
        assert not await AgentCRUD.clear_clock_ahead(s, aid, at)
        assert await AgentCRUD.record_clock_ahead(s, aid, 900, at)
        assert not await AgentCRUD.clear_clock_ahead(s, aid, at)
        assert await AgentCRUD.clear_clock_ahead(s, aid, at + timedelta(microseconds=1))
        await s.commit()
    async with worker_db() as s:
        assert await _lead(s, aid) is None


async def test_naive_timestamps_compare_as_utc(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    aid, _, _ = await _seed(worker_db)
    at = utc_now()
    async with worker_db() as s:
        assert await AgentCRUD.record_clock_ahead(s, aid, 900, at)
        naive_before = (at - timedelta(seconds=1)).replace(tzinfo=None)
        assert not await AgentCRUD.clear_clock_ahead(s, aid, naive_before)
        naive_after = (at + timedelta(seconds=1)).replace(tzinfo=None)
        assert await AgentCRUD.clear_clock_ahead(s, aid, naive_after)
        await s.commit()


async def test_a_naive_result_from_a_fast_clock_is_refused_and_recorded(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """A result stamped with no zone is UTC, as the database stores it."""
    aid, cid, _ = await _seed(worker_db)
    async with worker_db() as s:
        out = await CheckResultCoreService.process_agent_report(
            s,
            _report(aid, _result(cid, (utc_now() + FAST).replace(tzinfo=None))),
            verified_key_hash=None,
        )
        await s.commit()
    assert out["results_failed"] == 1
    async with worker_db() as s:
        lead = await _lead(s, aid)
    assert lead is not None and 1790 <= lead <= 1800


async def _hammer(
    worker_db: async_sessionmaker[AsyncSession],
    aid: UUID,
    write: Callable[[AsyncSession], Awaitable[bool]],
    seconds: float = 3.0,
) -> dict[str, int]:
    """Four heartbeat-like writers take the agent row FOR NO KEY UPDATE,
    update it and commit, in a loop, beside two writers running `write` under
    a 1 ms lock_timeout: any wait on the row lock in `write` fails."""
    stop = time.monotonic() + seconds
    counts = {"written": 0, "skipped": 0, "lock_timeout": 0, "other": 0}

    async def heartbeat() -> None:
        while time.monotonic() < stop:
            async with worker_db() as s:
                await AgentCRUD.lock_without_key(s, aid)
                await s.execute(
                    update(Agent)
                    .where(Agent.id == aid)
                    .values(last_seen=utc_now())
                    .execution_options(synchronize_session=False)
                )
                await asyncio.sleep(0.002)
                await s.commit()

    async def writer() -> None:
        while time.monotonic() < stop:
            async with worker_db() as s:
                await s.execute(text("SET LOCAL lock_timeout = '1ms'"))
                try:
                    ok = await write(s)
                    await s.commit()
                    counts["written" if ok else "skipped"] += 1
                except DBAPIError as e:
                    await s.rollback()
                    if "lock timeout" in str(e).lower():
                        counts["lock_timeout"] += 1
                    else:
                        counts["other"] += 1

    await asyncio.gather(*(heartbeat() for _ in range(4)), writer(), writer())
    return counts


async def test_the_clock_write_never_waits_on_a_busy_row_under_load(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    aid, _, _ = await _seed(worker_db)

    async def record(s: AsyncSession) -> bool:
        return await AgentCRUD.record_clock_ahead(s, aid, 600, utc_now())

    counts = await _hammer(worker_db, aid, record)

    assert counts["lock_timeout"] == 0 and counts["other"] == 0, counts
    assert counts["written"] > 0 and counts["skipped"] > 0, counts


async def test_a_plain_update_waits_under_the_same_load(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """Control: the same load makes an ordinary UPDATE of the row wait (its
    1 ms lock_timeout fires), so the test above measures something."""
    aid, _, _ = await _seed(worker_db)

    async def plain(s: AsyncSession) -> bool:
        await s.execute(
            update(Agent)
            .where(Agent.id == aid)
            .values(clock_ahead_seconds=1)
            .execution_options(synchronize_session=False)
        )
        return True

    counts = await _hammer(worker_db, aid, plain)

    assert counts["lock_timeout"] > 0, counts
