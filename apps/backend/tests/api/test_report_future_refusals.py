"""Results a report refuses as stamped ahead are counted, apart from the clock.

A result stamped more than `RESULT_CLOCK_TOLERANCE` past the server's clock is
refused and lost. Each is counted once, by its id (`refused_future_results`,
ON CONFLICT DO NOTHING, so a report sent again counts nothing), per episode: a
loss more than a day after the last starts the count again, from it
(`future_refused_since`). The count is a plain write that is never skipped, run
last in the report after its admission read, so a right clock's lost backlog
shows (a red "N results lost (stamped ahead) since ..." for a day) whatever
the clock badge says, and the next report, a replay pass or a busy row never
clears or loses it, nor waits behind an operator's write queued after it. The
clock state follows the report's own lead alone.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import AuthenticationException
from app.core.rate_limit import limiter
from app.crud.agent_crud import AgentCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.check_result_model import CheckResult
from app.models.refused_future_result_model import RefusedFutureResult
from app.services.core.admin_agent_core_service import AdminAgentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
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
from fixtures.factories import make_agent, make_check
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, update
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
    since = at - timedelta(hours=3)
    agent = make_agent(
        future_refused_count=7, last_future_refusal_at=at, future_refused_since=since
    )
    db.add(agent)
    await db.flush()

    shown = await AdminAgentCoreService.get_agent(db, agent.id)

    assert (
        shown.future_refused_count,
        shown.last_future_refusal_at,
        shown.future_refused_since,
    ) == (7, at, since)


# -- Once each, per episode -----------------------------------------------------


async def _episode(db: AsyncSession, agent_id: UUID) -> tuple[int, datetime | None]:
    row = (
        await db.execute(
            select(Agent.future_refused_count, Agent.future_refused_since)
            .where(Agent.id == agent_id)
            .execution_options(populate_existing=True)
        )
    ).one()
    return row[0], row[1]


async def test_a_resent_report_counts_its_lost_results_once(db: AsyncSession) -> None:
    """The agent resends a batch whose answer it never got: its stored
    results are kept once, and its refused results are counted once."""
    agent, check_id = await agent_with_check(db, approval_status="active")
    batch = agent_report(
        agent.id,
        check_result(check_id, utc_now() + timedelta(minutes=10)),
        ahead=timedelta(0),
    )

    await send_report(db, batch)
    resent = await statements_run(db, batch)

    assert (await _refusals(db, agent.id))[0] == 1
    assert not [s for s in resent if s.startswith("UPDATE agents")]


async def test_a_resent_report_stores_its_results_once(db: AsyncSession) -> None:
    """Control: the stored results of the same resend are not doubled."""
    agent, check_id = await agent_with_check(db, approval_status="active")
    batch = agent_report(
        agent.id, check_result(check_id, utc_now()), ahead=timedelta(0)
    )
    await send_report(db, batch)
    await send_report(db, batch)

    stored = await db.scalar(
        select(func.count())
        .select_from(CheckResult)
        .where(CheckResult.agent_id == agent.id)
    )
    assert stored == 1


async def test_a_refused_result_is_counted_once_by_its_id(db: AsyncSession) -> None:
    """A result the agent sends again under the same id, restamped, is the
    same lost result."""
    agent, check_id = await agent_with_check(db, approval_status="active")
    result_id = str(uuid4())
    for minutes in (10, 11):
        result = check_result(
            check_id, utc_now() + timedelta(minutes=minutes)
        ).model_copy(update={"result_id": result_id})
        await send_report(db, agent_report(agent.id, result, ahead=timedelta(0)))

    assert (await _refusals(db, agent.id))[0] == 1


async def test_results_without_ids_are_told_apart_by_check_and_stamp(
    db: AsyncSession,
) -> None:
    """With no id, a result is the one its check and stamp name, as stored
    results are: two stamps are two losses."""
    agent, check_id = await agent_with_check(db, approval_status="active")

    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            check_result(check_id, utc_now() + timedelta(minutes=11)),
            ahead=timedelta(0),
        ),
    )

    assert (await _refusals(db, agent.id))[0] == 2


async def test_a_loss_after_a_quiet_day_starts_a_new_count(db: AsyncSession) -> None:
    """10,000 lost 90 days ago, then one today: the count is 1, since today,
    not the lifetime total."""
    agent, check_id = await agent_with_check(
        db,
        approval_status="active",
        future_refused_count=10_000,
        last_future_refusal_at=utc_now() - timedelta(days=90),
        future_refused_since=utc_now() - timedelta(days=91),
    )
    before = utc_now()

    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            ahead=timedelta(0),
        ),
    )

    count, since = await _episode(db, agent.id)
    assert count == 1 and since is not None and since >= before


async def test_losses_within_a_day_add_to_their_episode(db: AsyncSession) -> None:
    started = utc_now() - timedelta(hours=5)
    agent, check_id = await agent_with_check(
        db,
        approval_status="active",
        future_refused_count=5,
        last_future_refusal_at=utc_now() - timedelta(hours=2),
        future_refused_since=started,
    )

    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            ahead=timedelta(0),
        ),
    )

    assert await _episode(db, agent.id) == (6, started)


async def test_the_purge_drops_refused_ids_past_the_window(db: AsyncSession) -> None:
    agent, check_id = await agent_with_check(db, approval_status="active")
    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            check_result(check_id, utc_now() + timedelta(minutes=11)),
            ahead=timedelta(0),
        ),
    )
    oldest = await db.scalar(
        select(RefusedFutureResult.result_id)
        .where(RefusedFutureResult.agent_id == agent.id)
        .limit(1)
    )
    await db.execute(
        update(RefusedFutureResult)
        .where(RefusedFutureResult.result_id == oldest)
        .values(refused_at=utc_now() - timedelta(hours=25))
    )

    purged = await CheckResultCoreService.purge_expired_future_refusals(db)

    left = await db.scalar(
        select(func.count())
        .select_from(RefusedFutureResult)
        .where(RefusedFutureResult.agent_id == agent.id)
    )
    assert purged >= 1 and left == 1


async def test_a_count_past_2_to_the_62_still_adds(db: AsyncSession) -> None:
    """At most 10,000 results a report; the column is BIGINT-wide."""
    agent, check_id = await agent_with_check(
        db,
        approval_status="active",
        future_refused_count=2**62,
        last_future_refusal_at=utc_now(),
        future_refused_since=utc_now(),
    )

    await send_report(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() + timedelta(minutes=10)),
            ahead=timedelta(0),
        ),
    )

    assert (await _refusals(db, agent.id))[0] == 2**62 + 1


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


# -- The count's plain update and operator writes, real commits -------------------


async def _refusing_report(
    worker_db: async_sessionmaker[AsyncSession],
    aid: UUID,
    cid: UUID,
    done_at: list[float],
    outcomes: list[str],
    name: str = "report",
) -> None:
    async with worker_db() as s:
        try:
            await CheckResultCoreService.process_agent_report(
                s,
                agent_report(
                    aid,
                    check_result(cid, utc_now() + timedelta(minutes=10)),
                    ahead=timedelta(0),
                ),
                verified_key_hash=None,
            )
            done_at.append(time.monotonic())
            await s.commit()
            outcomes.append(f"{name}: ok")
        except Exception as e:
            await s.rollback()
            outcomes.append(f"{name}: {type(e).__name__}: {e}"[:300])


def _gate_admission(
    monkeypatch: pytest.MonkeyPatch,
    gates: dict[str, tuple[asyncio.Event, asyncio.Event]],
    order: list[str],
) -> None:
    """Hold each report, in `order`, just after its admission read."""
    original = AgentCoreService.require_still_admitted

    async def gated(db: AsyncSession, agent_id: UUID, key_hash: str | None) -> None:
        await original(db, agent_id, key_hash)
        name = order.pop(0)
        admitted, release = gates[name]
        admitted.set()
        await release.wait()

    monkeypatch.setattr(AgentCoreService, "require_still_admitted", staticmethod(gated))


async def _operator_write(
    worker_db: async_sessionmaker[AsyncSession],
    aid: UUID,
    kind: str,
    outcomes: list[str],
) -> None:
    async with worker_db() as s:
        try:
            if kind == "pause":
                await AgentCoreService.pause_agent(s, aid, reason="maint")
            elif kind == "revoke":
                await AgentKeyCoreService.revoke_agent_key(s, aid)
            else:
                await AgentCoreService.delete_agent(s, aid, actor_is_admin=True)
            await s.commit()
            outcomes.append(f"{kind}: ok")
        except Exception as e:
            await s.rollback()
            outcomes.append(f"{kind}: {type(e).__name__}: {e}"[:300])


@pytest.mark.parametrize("kind", ["pause", "revoke", "delete"])
async def test_the_count_never_waits_behind_a_queued_operator_write(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """The report is admitted (FOR KEY SHARE), an operator's FOR UPDATE (pause,
    revoke) or DELETE queues behind it, then the report writes its count: it
    does not wait for the queued writer, which waits for it."""
    aid, c1, _ = await seed_agent_with_checks(worker_db)
    gate = (asyncio.Event(), asyncio.Event())
    _gate_admission(monkeypatch, {"r": gate}, ["r"])
    outcomes: list[str] = []
    done_at: list[float] = []

    rep = asyncio.create_task(_refusing_report(worker_db, aid, c1, done_at, outcomes))
    await asyncio.wait_for(gate[0].wait(), 5)
    op = asyncio.create_task(_operator_write(worker_db, aid, kind, outcomes))
    await asyncio.sleep(1.5)  # queued, past deadlock_timeout
    assert not op.done(), outcomes
    released = time.monotonic()
    gate[1].set()
    await asyncio.wait_for(asyncio.gather(rep, op), 15)

    assert "report: ok" in outcomes, outcomes
    assert f"{kind}: ok" in outcomes, outcomes
    assert done_at[0] - released < 1.0


async def test_two_refusing_reports_and_a_queued_pause_finish(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aid, c1, c2 = await seed_agent_with_checks(worker_db)
    g1 = (asyncio.Event(), asyncio.Event())
    g2 = (asyncio.Event(), asyncio.Event())
    _gate_admission(monkeypatch, {"r1": g1, "r2": g2}, ["r1", "r2"])
    outcomes: list[str] = []
    done_at: list[float] = []

    t1 = asyncio.create_task(
        _refusing_report(worker_db, aid, c1, done_at, outcomes, "r1")
    )
    await asyncio.wait_for(g1[0].wait(), 5)
    t2 = asyncio.create_task(
        _refusing_report(worker_db, aid, c2, done_at, outcomes, "r2")
    )
    await asyncio.wait_for(g2[0].wait(), 5)
    op = asyncio.create_task(_operator_write(worker_db, aid, "pause", outcomes))
    await asyncio.sleep(1.0)
    g1[1].set()
    g2[1].set()
    await asyncio.wait_for(asyncio.gather(t1, t2, op), 20)

    assert sorted(outcomes) == ["pause: ok", "r1: ok", "r2: ok"], outcomes
    async with worker_db() as s:
        assert (await _refusals(s, aid))[0] == 2


async def test_eight_concurrent_refusing_reports_count_exactly(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """Eight reports of one agent at once, each refusing 3 and storing 1: the
    count is 24, with no lost update and no deadlock."""
    aid, c1, c2 = await seed_agent_with_checks(worker_db)
    outcomes: list[str] = []

    async def one(n: int) -> None:
        async with worker_db() as s:
            try:
                await CheckResultCoreService.process_agent_report(
                    s,
                    agent_report(
                        aid,
                        *[
                            check_result(c1, utc_now() + timedelta(minutes=10 + k))
                            for k in range(3)
                        ],
                        check_result(c2, utc_now() - timedelta(seconds=n + 1)),
                        ahead=timedelta(0),
                    ),
                    verified_key_hash=None,
                )
                await s.commit()
                outcomes.append("ok")
            except Exception as e:
                await s.rollback()
                outcomes.append(f"{type(e).__name__}: {e}"[:200])

    await asyncio.wait_for(asyncio.gather(*(one(n) for n in range(8))), 30)
    assert outcomes == ["ok"] * 8, outcomes
    async with worker_db() as s:
        assert (await _refusals(s, aid))[0] == 24


@pytest_asyncio.fixture
async def agent_client(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def test_every_keyed_report_ends_in_an_agent_update(
    agent_client: AsyncClient, db: AsyncSession
) -> None:
    """Every report sent with the agent's key ends in an update of the agent's row
    (`api_key_last_used`), left out while another write holds it."""
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    connection = (await db.connection()).sync_connection
    assert connection is not None
    seen: list[str] = []

    def record(*args: Any) -> None:
        seen.append(" ".join(str(args[2]).split()))

    event.listen(connection.engine, "before_cursor_execute", record)
    try:
        resp = await agent_client.post(
            "/api/v1/agent/reports",
            json={
                "agent_id": str(agent.id),
                "timestamp": utc_now().isoformat(),
                "checks": [
                    {
                        "timestamp": utc_now().isoformat(),
                        "success": True,
                        "latency_ms": 5.0,
                        "check_id": str(check.id),
                        "display_name": "probe",
                        "check_type": "ping",
                        "target": "192.0.2.10",
                    }
                ],
            },
            headers={"Authorization": f"Bearer {key}"},
        )
    finally:
        event.remove(connection.engine, "before_cursor_execute", record)

    assert resp.status_code == 202, resp.text
    agent_writes = [s for s in seen if s.startswith("UPDATE agents")]
    assert any("api_key_last_used" in s for s in agent_writes), seen


async def test_a_healthy_report_writes_no_agent_row(db: AsyncSession) -> None:
    agent, check_id = await agent_with_check(db, approval_status="active")

    healthy = await statements_run(
        db,
        agent_report(agent.id, check_result(check_id, utc_now()), ahead=timedelta(0)),
    )
    no_clock = await statements_run(
        db,
        agent_report(
            agent.id,
            check_result(check_id, utc_now() - timedelta(seconds=5)),
            ahead=None,
        ),
    )

    assert not [s for s in healthy if s.startswith("UPDATE agents")]
    assert len(healthy) == len(no_clock), (healthy, no_clock)
