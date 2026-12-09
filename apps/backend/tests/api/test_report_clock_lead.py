"""How a report keeps, or clears, how far ahead its agent's clock is.

Every report carries the agent's clock at send time (`timestamp`, set on every
POST, replays included). Its offset from the server's clock when the report
arrives is the agent's clock lead, which puts the agent in one of three states
(`app/core/clock_lead.py`): OK, FAST past a minute, REFUSING past
`RESULT_CLOCK_TOLERANCE`, each left only past a dead band. The agent row
(`clock_ahead_seconds`, `clock_ahead_at`) is written only when the state
changes, with the lead at that moment, judged on the agent's row first, and
never waits for a busy row. The results' own stamps decide only their refusal,
never the lead.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import app.services.core.check_result_core_service as check_result_module
import pytest
import pytest_asyncio
from app.core.clock_lead import (
    RESULT_CLOCK_TOLERANCE,
    clock_refusing,
    clock_state,
    next_clock_state,
    shown_minutes,
)
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import AuthenticationException, AuthorizationException
from app.core.rate_limit import limiter
from app.crud.agent_crud import AgentCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.enum_model import ClockState
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.admin_agent_core_service import AdminAgentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.factories import make_agent, make_check
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text, update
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


def _report(
    agent_id: UUID, *results: CheckResultCreate, ahead: timedelta | None
) -> AgentReportRequest:
    """A report sent by a clock `ahead` of the server's (None: no clock)."""
    sent_at = None if ahead is None else utc_now() + ahead
    return AgentReportRequest(
        agent_id=agent_id, timestamp=sent_at, checks=list(results)
    )


async def _send(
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


# -- The lead is the report's own clock ---------------------------------------


async def test_a_clock_2_minutes_fast_gets_a_lead_before_any_refusal(
    db: AsyncSession,
) -> None:
    """Its results are within the tolerance and stored; the clock is still
    shown as fast."""
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() + timedelta(minutes=2)),
            ahead=timedelta(minutes=2),
        ),
    )

    assert (out["results_processed"], out["results_failed"]) == (1, 0)
    lead = await _lead(db, agent.id)
    assert lead is not None and 115 <= lead <= 120


async def test_a_corrected_clock_clears_on_its_next_report(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now() + FAST), ahead=FAST))
    assert await _lead(db, agent.id) is not None

    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(0)))

    assert await _lead(db, agent.id) is None


async def test_a_clock_within_30_seconds_clears_the_lead(db: AsyncSession) -> None:
    """`CLOCK_CLEAR_MARGIN`: a clock corrected to within 30 s counts as right."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now() + FAST), ahead=FAST))

    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=30)),
    )

    assert await _lead(db, agent.id) is None


async def test_a_clock_between_30_and_60_seconds_fast_leaves_the_row(
    db: AsyncSession,
) -> None:
    """The dead band: neither recorded nor cleared, so a lead stays and a
    clock with none gets none."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=45))
    )
    assert await _lead(db, agent.id) is None

    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=FAST))
    await _send(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=45))
    )

    assert await _lead(db, agent.id) is not None


async def test_a_slow_clock_is_not_flagged(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")

    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=-FAST))

    assert await _lead(db, agent.id) is None


async def test_a_replayed_batch_from_a_correct_clock_sets_no_lead(
    db: AsyncSession,
) -> None:
    """Results the agent stored an hour ago, sent now by a right clock."""
    agent, check_id = await _agent_with_check(db, approval_status="active")

    await _send(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() - timedelta(hours=1)),
            ahead=timedelta(0),
        ),
    )

    assert await _lead(db, agent.id) is None


async def test_a_replay_delayed_by_about_the_lead_keeps_it(db: AsyncSession) -> None:
    """The clock is 10 min fast and stays so. A batch made about 9.5 min ago
    lands 30 s ahead, but the report is sent by the same fast clock."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    lead = timedelta(minutes=10)
    await _send(db, _report(agent.id, _result(check_id, utc_now() + lead), ahead=lead))

    out = await _send(
        db,
        _report(
            agent.id, _result(check_id, utc_now() + timedelta(seconds=30)), ahead=lead
        ),
    )

    assert out["results_processed"] == 1
    kept = await _lead(db, agent.id)
    assert kept is not None and 595 <= kept <= 600


async def test_a_partly_corrected_clock_shows_its_new_lead(db: AsyncSession) -> None:
    """Refused at 6 min fast, then set to 2 min fast: the figure follows."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    six = timedelta(minutes=6)
    out = await _send(
        db, _report(agent.id, _result(check_id, utc_now() + six), ahead=six)
    )
    assert out["results_failed"] == 1
    assert (await _lead(db, agent.id) or 0) >= 355

    two = timedelta(minutes=2)
    await _send(db, _report(agent.id, _result(check_id, utc_now() + two), ahead=two))

    lead = await _lead(db, agent.id)
    assert lead is not None and 115 <= lead <= 120


async def _lead_after(
    db: AsyncSession, stored: int | None, *aheads: float
) -> tuple[int | None, int]:
    """The agent's stored lead after reports `aheads` seconds fast, from a
    row holding `stored`, and how many of those reports wrote the row."""
    agent, check_id = await _agent_with_check(
        db,
        approval_status="active",
        clock_ahead_seconds=stored,
        clock_ahead_at=None if stored is None else utc_now(),
    )
    writes = 0
    for seconds in aheads:
        writes += _agent_writes(
            await _statements(
                db,
                _report(
                    agent.id,
                    _result(check_id, utc_now()),
                    ahead=timedelta(seconds=seconds),
                ),
            )
        )
    return await _lead(db, agent.id), writes


async def test_a_clock_hovering_at_5_minutes_writes_nothing_after_entry(
    db: AsyncSession,
) -> None:
    lead, writes = await _lead_after(db, 310, 299, 301, 299, 301, 299, 301)

    assert (lead, writes) == (310, 0)


async def test_a_clock_jittering_across_5_minutes_writes_once(
    db: AsyncSession,
) -> None:
    """From OK: entering FAST just under 300 s, then REFUSING past it; the
    jitter after that is inside the refusing dead band."""
    lead, writes = await _lead_after(db, None, 299.6, 300.4, 301.6, 300.4, 301.6)

    assert writes == 2
    assert lead is not None and lead > 300


async def test_a_clock_jittering_below_5_minutes_writes_once(
    db: AsyncSession,
) -> None:
    """Control: the same jitter at 295/298 s is one state, FAST."""
    _, writes = await _lead_after(db, None, 295.4, 298.6, 295.4, 298.6)

    assert writes == 1


async def test_a_clock_hovering_at_a_minute_writes_nothing_after_entry(
    db: AsyncSession,
) -> None:
    lead, writes = await _lead_after(db, 61, 59, 61, 45, 61, 59)

    assert (lead, writes) == (61, 0)


async def test_a_drift_from_2_to_4_minutes_writes_nothing(db: AsyncSession) -> None:
    """One state, FAST: the figure stays as recorded."""
    lead, writes = await _lead_after(db, 120, 150, 180, 210, 240)

    assert writes == 0
    assert lead == 120 and shown_minutes(lead) == 2


async def test_a_refusing_clock_down_to_280_seconds_stays_refusing(
    db: AsyncSession,
) -> None:
    lead, writes = await _lead_after(db, 310, 280)

    assert (lead, writes) == (310, 0)


async def test_a_refusing_clock_down_to_260_seconds_is_fast(db: AsyncSession) -> None:
    lead, writes = await _lead_after(db, 310, 260)

    assert writes == 1
    assert lead is not None and 255 <= lead <= 260


async def test_a_fast_clock_down_to_45_seconds_stays_fast(db: AsyncSession) -> None:
    """The figure is as of when it was recorded: 5 min, not 1."""
    lead, writes = await _lead_after(db, 300, 45)

    assert (lead, writes) == (300, 0)


async def test_a_lead_drifting_past_the_tolerance_is_rewritten(
    db: AsyncSession,
) -> None:
    """Recorded 250 s ("4 min fast"), then 305 s: its results are refused, so
    the row moves to the refusing side, though the lead moved under a
    minute."""
    agent, check_id = await _agent_with_check(
        db,
        approval_status="active",
        clock_ahead_seconds=250,
        clock_ahead_at=utc_now() - timedelta(minutes=5),
    )
    ahead = timedelta(seconds=305)

    out = await _send(
        db, _report(agent.id, _result(check_id, utc_now() + ahead), ahead=ahead)
    )

    assert out["results_failed"] == 1
    lead = await _lead(db, agent.id)
    assert lead is not None and lead > 300, lead


async def test_a_clock_4_minutes_fast_is_stored_and_shows_4_minutes(
    db: AsyncSession,
) -> None:
    """Control: inside the tolerance, its results are stored."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    ahead = timedelta(minutes=4)

    out = await _send(
        db, _report(agent.id, _result(check_id, utc_now() + ahead), ahead=ahead)
    )

    assert out["results_failed"] == 0
    lead = await _lead(db, agent.id)
    assert lead is not None and shown_minutes(lead) == 4, lead


async def test_61_seconds_drifting_to_45_keeps_1_minute(db: AsyncSession) -> None:
    """In the band the recorded state stays, and nothing is written."""
    agent, check_id = await _agent_with_check(
        db, approval_status="active", clock_ahead_seconds=61, clock_ahead_at=utc_now()
    )

    await _send(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=45))
    )

    assert await _lead(db, agent.id) == 61


async def test_a_server_clock_jump_does_not_freeze_the_lead(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's clock runs an hour ahead for a while and records a lead
    then; once both clocks are right, the next report clears it."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    jump = timedelta(hours=1)
    real = check_result_module.utc_now
    monkeypatch.setattr(check_result_module, "utc_now", lambda: real() + jump)
    await _send(
        db,
        _report(
            agent.id, _result(check_id, real()), ahead=jump + timedelta(minutes=10)
        ),
    )
    assert await _lead(db, agent.id) is not None
    monkeypatch.setattr(check_result_module, "utc_now", real)

    out = await _send(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(0))
    )

    assert out["results_processed"] == 1
    assert await _lead(db, agent.id) is None


async def test_a_report_without_a_clock_leaves_the_lead(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=FAST))

    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=None))

    assert await _lead(db, agent.id) is not None


async def test_a_naive_report_timestamp_is_utc(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    naive = (utc_now() + FAST).replace(tzinfo=None)

    await _send(
        db,
        AgentReportRequest(
            agent_id=agent.id, timestamp=naive, checks=[_result(check_id, utc_now())]
        ),
    )

    lead = await _lead(db, agent.id)
    assert lead is not None and 1795 <= lead <= 1800


async def test_a_lead_from_the_year_9999_fits(db: AsyncSession) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    far = datetime.fromisoformat("9999-12-31T23:59:59+00:00")

    await _send(
        db,
        AgentReportRequest(
            agent_id=agent.id, timestamp=far, checks=[_result(check_id, utc_now())]
        ),
    )

    assert (await _lead(db, agent.id) or 0) > 2.4e11


# -- A healthy agent pays nothing ---------------------------------------------


async def _statements(db: AsyncSession, report: AgentReportRequest) -> list[str]:
    connection = (await db.connection()).sync_connection
    assert connection is not None
    seen: list[str] = []

    def count(*args: Any) -> None:
        seen.append(" ".join(str(args[2]).split()))

    event.listen(connection, "before_cursor_execute", count)
    try:
        await _send(db, report)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    return seen


async def test_a_healthy_agent_runs_no_extra_statement(db: AsyncSession) -> None:
    """A right clock with no lead recorded runs exactly the statements a
    report with no clock at all runs: nothing reads or writes the lead."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=None))

    with_clock = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(0))
    )
    without_clock = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=None)
    )

    assert len(with_clock) == len(without_clock), (with_clock, without_clock)
    assert not [s for s in with_clock if s.startswith("UPDATE agents")]


def _agent_writes(statements: list[str]) -> int:
    return sum(1 for s in statements if s.startswith("UPDATE agents"))


async def test_a_clock_hovering_at_the_margin_is_written_once(
    db: AsyncSession,
) -> None:
    """A clock about a minute fast, jittering across the record line (65 s,
    58 s, ...), is written once: below the line is the dead band, not a
    clear."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    writes = 0
    for i in range(6):
        ahead = timedelta(seconds=65 if i % 2 == 0 else 58)
        writes += _agent_writes(
            await _statements(
                db, _report(agent.id, _result(check_id, utc_now()), ahead=ahead)
            )
        )

    assert writes == 1
    assert await _lead(db, agent.id) is not None


async def test_a_lead_moving_within_a_minute_is_written_once(
    db: AsyncSession,
) -> None:
    """Control: a lead past the margin that moves by less than a minute."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    writes = 0
    for i in range(6):
        ahead = timedelta(seconds=65 if i % 2 == 0 else 75)
        writes += _agent_writes(
            await _statements(
                db, _report(agent.id, _result(check_id, utc_now()), ahead=ahead)
            )
        )

    assert writes == 1


async def test_right_and_slow_clocks_run_the_statements_of_a_report_without_one(
    db: AsyncSession,
) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=None))

    def shape(statements: list[str]) -> list[str]:
        return [" ".join(s.split(" ")[:2]) for s in statements]

    right = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=-3))
    )
    slow = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=-FAST)
    )
    none = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=None)
    )

    assert shape(right) == shape(none), (right, none)
    assert shape(slow) == shape(none), (slow, none)


async def test_a_drift_across_the_tolerance_is_written_once(
    db: AsyncSession,
) -> None:
    """290 s, 295 s, 310 s, 315 s: the one write after the first is the move
    from FAST to REFUSING."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=290)),
    )
    writes = 0
    for seconds in (295, 310, 315):
        writes += _agent_writes(
            await _statements(
                db,
                _report(
                    agent.id,
                    _result(check_id, utc_now()),
                    ahead=timedelta(seconds=seconds),
                ),
            )
        )

    assert writes == 1
    lead = await _lead(db, agent.id)
    assert lead is not None and lead > 300, lead


async def test_right_clocks_up_to_a_minute_fast_run_no_extra_statement(
    db: AsyncSession,
) -> None:
    """From OK, a clock up to a minute fast (and a slow one) runs the
    statements of a report with no clock, and leaves no lead."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=None))

    def shape(statements: list[str]) -> list[str]:
        return [" ".join(s.split(" ")[:3]) for s in statements]

    none = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=None)
    )
    for seconds in (-3600.0, -2.0, -0.4, 0.0, 29.9, 30.9, 45.0, 59.9, 60.0):
        right = await _statements(
            db,
            _report(
                agent.id, _result(check_id, utc_now()), ahead=timedelta(seconds=seconds)
            ),
        )
        assert shape(right) == shape(none), (seconds, right, none)
    assert await _lead(db, agent.id) is None


def test_a_refusing_lead_never_reads_under_5_minutes() -> None:
    """`shown_minutes` of any lead past the tolerance is at least 5, and one
    shown under 5 is within it."""
    limit = int(RESULT_CLOCK_TOLERANCE.total_seconds())
    for seconds in range(31, 100_000):
        shown = shown_minutes(seconds)
        assert shown >= 1
        if seconds > limit:
            assert shown >= 5, seconds
        if shown <= 4:
            assert seconds <= limit, seconds


async def test_a_steady_fast_clock_runs_no_extra_statement(db: AsyncSession) -> None:
    """Control for the write's gate: a lead already recorded, unchanged
    within the margin, is not written again."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send(db, _report(agent.id, _result(check_id, utc_now()), ahead=FAST))

    again = await _statements(
        db, _report(agent.id, _result(check_id, utc_now()), ahead=FAST)
    )

    assert not [s for s in again if s.startswith("UPDATE agents")]


# -- Exact leads, the server's clock held still --------------------------------


async def _send_at(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    agent_id: UUID,
    check_id: UUID,
    lead: float,
    result_leads: tuple[float, ...] | None = None,
) -> dict[str, Any]:
    """A report sent `lead` seconds ahead of a server clock held still, so
    the lead is exact; its results stamped `result_leads` ahead (by default
    at the report's own instant)."""
    now = utc_now()
    with monkeypatch.context() as held:
        held.setattr(check_result_module, "utc_now", lambda: now)
        leads = (lead,) if result_leads is None else result_leads
        return await _send(
            db,
            AgentReportRequest(
                agent_id=agent_id,
                timestamp=now + timedelta(seconds=lead),
                checks=[_result(check_id, now + timedelta(seconds=r)) for r in leads],
            ),
        )


async def test_a_lead_just_past_5_minutes_reads_refusing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """300.5 s is past the tolerance (its result is refused) and is stored
    rounded up, 301, so it reads REFUSING, not FAST."""
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send_at(db, monkeypatch, agent.id, check_id, 300.5)

    assert out["results_failed"] == 1
    assert await _lead(db, agent.id) == 301
    assert clock_refusing(await _lead(db, agent.id))


async def test_a_fast_clock_settling_just_past_5_minutes_reads_refusing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, check_id = await _agent_with_check(
        db, approval_status="active", clock_ahead_seconds=120, clock_ahead_at=utc_now()
    )

    for _ in range(3):
        out = await _send_at(db, monkeypatch, agent.id, check_id, 300.9)
        assert out["results_failed"] == 1

    assert clock_refusing(await _lead(db, agent.id))


async def test_a_lead_of_exactly_5_minutes_is_fast_and_stored(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the refusal is strictly past the tolerance, and so is
    REFUSING."""
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send_at(db, monkeypatch, agent.id, check_id, 300.0)

    assert (out["results_processed"], out["results_failed"]) == (1, 0)
    assert await _lead(db, agent.id) == 300
    assert not clock_refusing(await _lead(db, agent.id))


async def test_a_refusing_clock_back_to_290_seconds_stays_refusing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dead band: at 290 s its results are stored again, yet the state
    stays REFUSING until 270 s, which is why the red badge says results "may
    be lost", not that they are refused."""
    agent, check_id = await _agent_with_check(db, approval_status="active")
    first = await _send_at(db, monkeypatch, agent.id, check_id, 301)
    assert first["results_failed"] == 1

    out = await _send_at(db, monkeypatch, agent.id, check_id, 290)

    assert (out["results_processed"], out["results_failed"]) == (1, 0)
    assert clock_refusing(await _lead(db, agent.id))


async def test_a_refusing_report_can_store_its_older_results(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusal is per result, the state per report: a clock 305 s fast sends
    a batch stamped over the seconds before, and those within the tolerance
    are stored. The red badge's "may be lost" holds for both."""
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send_at(
        db, monkeypatch, agent.id, check_id, 305, result_leads=(305, 303, 299, 297, 295)
    )

    assert (out["results_processed"], out["results_failed"]) == (3, 2)
    assert clock_refusing(await _lead(db, agent.id))


async def test_a_clock_at_301_seconds_is_refusing_and_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send_at(db, monkeypatch, agent.id, check_id, 301)

    assert out["results_failed"] == 1
    assert clock_refusing(await _lead(db, agent.id))


async def test_a_clock_at_290_seconds_from_ok_is_fast_and_stored(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send_at(db, monkeypatch, agent.id, check_id, 290)

    assert (out["results_processed"], out["results_failed"]) == (1, 0)
    lead = await _lead(db, agent.id)
    assert lead == 290 and not clock_refusing(lead)


async def test_a_clock_goes_from_refusing_straight_to_ok(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")
    await _send_at(db, monkeypatch, agent.id, check_id, 3600)
    assert await _lead(db, agent.id) == 3600

    await _send_at(db, monkeypatch, agent.id, check_id, 30)
    assert await _lead(db, agent.id) is None

    await _send_at(db, monkeypatch, agent.id, check_id, 30.9)
    assert await _lead(db, agent.id) is None


_BASE = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
_STARTS: list[int | None] = [None, 31, 45, 61, 120, 270, 290, 300, 301, 400, 4000]


def _move(stored: int | None, lead_tenths: int) -> tuple[ClockState, int | None]:
    """One report, `lead_tenths` tenths of a second ahead and refusing no
    result, applied to a row holding `stored`: the state and lead after."""
    agent = make_agent(clock_ahead_seconds=stored)
    sent = _BASE + timedelta(microseconds=lead_tenths * 100_000)
    change = CheckResultCoreService._clock_lead_change(
        agent, sent, _BASE, newest_refused=None
    )
    after = stored if change is None else change.seconds
    return clock_state(after), after


def test_every_fractional_lead_follows_the_lines_from_every_state() -> None:
    """Every 0.1 s from -10 to 400 s from every start: the stored lead reads
    back as the state, each line holds for the real lead, and the state is a
    function of the start and the lead rounded up alone."""
    for stored in _STARTS:
        start = clock_state(stored)
        for tenths in range(-100, 4001):
            real = tenths / 10
            state, after = _move(stored, tenths)
            if after is not None:
                assert clock_refusing(after) == (state is ClockState.REFUSING)
            if real > RESULT_CLOCK_TOLERANCE.total_seconds():
                assert state is ClockState.REFUSING, (stored, real)
            if start is ClockState.OK:
                assert (state is not ClockState.OK) == (real > 60), (stored, real)
            if start is ClockState.FAST:
                assert (state is ClockState.OK) == (real <= 30), (stored, real)
            if start is ClockState.REFUSING:
                assert (state is ClockState.REFUSING) == (real > 270), (stored, real)
                assert (state is ClockState.OK) == (real <= 30), (stored, real)
            assert state is next_clock_state(start, -(-tenths // 10)), (stored, real)


def test_each_line_at_its_exact_value() -> None:
    assert _move(None, 600)[0] is ClockState.OK
    assert _move(None, 601) == (ClockState.FAST, 61)
    assert _move(120, 300)[0] is ClockState.OK
    assert _move(120, 301)[0] is ClockState.FAST
    assert _move(None, 3000) == (ClockState.FAST, 300)
    assert _move(None, 3001) == (ClockState.REFUSING, 301)
    assert _move(400, 2700) == (ClockState.FAST, 270)
    assert _move(400, 2701)[0] is ClockState.REFUSING
    assert _move(400, -5) == (ClockState.OK, None)


def test_every_stored_lead_reads_back_as_its_state() -> None:
    """Every move from every state, for every whole-second lead, stores a
    lead that `clock_state` reads back as the state moved to: the reason the
    state needs no column of its own."""
    stored_for = {ClockState.OK: None, ClockState.FAST: 120, ClockState.REFUSING: 400}
    for current, stored in stored_for.items():
        assert clock_state(stored) is current
        for lead in range(-400, 4000):
            moved = next_clock_state(current, lead)
            if moved is current:
                continue
            written = None if moved is ClockState.OK else lead
            assert clock_state(written) is moved, (current, lead, moved)


# -- Judged on the agent's row before it is written ---------------------------


async def test_a_changed_key_refuses_a_fast_report_with_nothing_to_store(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A regenerate or revoke that landed while the report was in flight
    refuses it 401 and its lead is not written, even with nothing stored."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent, check_id = await _agent_with_check(
        db, approval_status="active", api_key_hash="current-hash"
    )

    with pytest.raises(AuthenticationException):
        await _send(
            db,
            _report(agent.id, _result(check_id, utc_now() + FAST), ahead=FAST),
            verified_key_hash="stale-hash",
        )
    assert await _lead(db, agent.id) is None


async def test_an_agent_out_of_active_refuses_a_fast_report_with_nothing_to_store(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent, check_id = await _agent_with_check(
        db, approval_status="paused", api_key_hash="h"
    )

    with pytest.raises(AuthorizationException):
        await _send(
            db,
            _report(agent.id, _result(check_id, utc_now() + FAST), ahead=FAST),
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
            _report(agent.id, _result(check_id, utc_now()), ahead=None),
            verified_key_hash="stale-hash",
        )


async def test_the_admin_api_shows_the_lead(db: AsyncSession) -> None:
    """The admin API's agent carries the lead as `dead_letter_count` is
    carried: on `AgentResponse`."""
    agent = make_agent(clock_ahead_seconds=420, clock_ahead_at=utc_now())
    db.add(agent)
    await db.flush()

    shown = await AdminAgentCoreService.get_agent(db, agent.id)

    assert shown.clock_ahead_seconds == 420
    assert shown.clock_ahead_at is not None


# -- A refused result moves the agent to REFUSING -----------------------------


async def test_a_fast_agent_whose_results_are_refused_turns_refusing(
    db: AsyncSession,
) -> None:
    """A FAST agent (120 s) replays a backlog stamped while its clock ran
    400 s ahead: the results are refused, so the agent is REFUSING with the
    larger lead, though the report's own clock is 120 s ahead."""
    agent, check_id = await _agent_with_check(
        db, approval_status="active", clock_ahead_seconds=120, clock_ahead_at=utc_now()
    )

    out = await _send(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() + timedelta(seconds=400)),
            ahead=timedelta(seconds=120),
        ),
    )

    assert out["results_failed"] == 1
    lead = await _lead(db, agent.id)
    assert lead is not None and 399 <= lead <= 400 and clock_refusing(lead)


async def test_refused_results_from_a_clock_now_slow_still_show(
    db: AsyncSession,
) -> None:
    """The clock ran more than 5 minutes fast while no report arrived, then
    was stepped back to 60 s slow: its replayed backlog is refused, and the
    agent is REFUSING by the refused results' lead."""
    agent, check_id = await _agent_with_check(db, approval_status="active")

    out = await _send(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() + timedelta(seconds=600)),
            ahead=timedelta(seconds=-60),
        ),
    )

    assert out["results_failed"] == 1
    lead = await _lead(db, agent.id)
    assert lead is not None and 599 <= lead <= 600 and clock_refusing(lead)


async def test_refused_results_in_a_report_without_a_clock_still_show(
    db: AsyncSession,
) -> None:
    agent, check_id = await _agent_with_check(db, approval_status="active")

    await _send(
        db,
        _report(agent.id, _result(check_id, utc_now() + FAST), ahead=None),
    )

    assert clock_refusing(await _lead(db, agent.id))


async def test_a_refusing_agent_refusing_again_writes_nothing(
    db: AsyncSession,
) -> None:
    agent, check_id = await _agent_with_check(
        db, approval_status="active", clock_ahead_seconds=400, clock_ahead_at=utc_now()
    )

    statements = await _statements(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() + timedelta(seconds=900)),
            ahead=timedelta(seconds=120),
        ),
    )

    assert _agent_writes(statements) == 0
    assert await _lead(db, agent.id) == 400


async def test_a_fast_agent_whose_results_are_stored_stays_fast(
    db: AsyncSession,
) -> None:
    """Control: a FAST agent's results within the tolerance are stored, and
    amber means "stored"."""
    agent, check_id = await _agent_with_check(
        db, approval_status="active", clock_ahead_seconds=120, clock_ahead_at=utc_now()
    )

    out = await _send(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() + timedelta(seconds=120)),
            ahead=timedelta(seconds=120),
        ),
    )

    assert (out["results_processed"], out["results_failed"]) == (1, 0)
    assert await _lead(db, agent.id) == 120


async def test_a_refusing_clock_back_to_45_seconds_shows_amber_1_minute(
    db: AsyncSession,
) -> None:
    """Amber is entered past a minute but held down to 30 s: a REFUSING
    clock back at 45 s is FAST with a stored 45 s, shown "clock 1 min fast"."""
    agent, check_id = await _agent_with_check(
        db, approval_status="active", clock_ahead_seconds=400, clock_ahead_at=utc_now()
    )

    await _send(
        db,
        _report(
            agent.id,
            _result(check_id, utc_now() + timedelta(seconds=44)),
            ahead=timedelta(seconds=45),
        ),
    )

    lead = await _lead(db, agent.id)
    assert lead is not None and 44 <= lead <= 45
    assert clock_state(lead) is ClockState.FAST and shown_minutes(lead) == 1


def test_the_lead_column_is_described_as_of_the_last_change_of_state() -> None:
    comment = Agent.__table__.c.clock_ahead_seconds.comment or ""

    assert "last report" not in comment
    assert "state" in comment


def test_the_report_docstring_names_the_badges_as_shown() -> None:
    doc = CheckResultCoreService.process_agent_report.__doc__ or ""

    assert '"results refused"' not in doc
    assert "results may be lost" in doc


# -- The report's timestamp on the wire ----------------------------------------


async def _post_report(
    client: AsyncClient, db: AsyncSession, stamp: Any, result_at: datetime
) -> tuple[Any, UUID]:
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    resp = await client.post(
        "/api/v1/agent/reports",
        json={
            "agent_id": str(agent.id),
            "timestamp": stamp,
            "checks": [
                {
                    "timestamp": result_at.isoformat(),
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
    return resp, agent.id


async def test_a_numeric_report_stamp_is_unix_seconds_past_2e10_too(
    client: AsyncClient, db: AsyncSession
) -> None:
    """An older agent sends `time.time()`. A number is seconds however large:
    a clock set to the year 2700 is REFUSING, not read as milliseconds into
    1970 and judged right while every result is refused."""
    far = utc_now().replace(year=2700)

    resp, agent_id = await _post_report(client, db, far.timestamp(), far)

    assert resp.status_code == 202, resp.text
    assert clock_refusing(await _lead(db, agent_id))


async def test_a_numeric_report_stamp_two_minutes_ahead_is_fast(
    client: AsyncClient, db: AsyncSession
) -> None:
    resp, agent_id = await _post_report(
        client, db, (utc_now() + timedelta(minutes=2)).timestamp(), utc_now()
    )

    assert resp.status_code == 202, resp.text
    lead = await _lead(db, agent_id)
    assert lead is not None and 118 <= lead <= 120


async def test_an_iso_report_stamp_from_the_year_2700_is_refusing(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Control: the form the agent sends now."""
    far = utc_now().replace(year=2700)

    resp, agent_id = await _post_report(client, db, far.isoformat(), far)

    assert resp.status_code == 202, resp.text
    assert clock_refusing(await _lead(db, agent_id))


async def test_a_numeric_report_stamp_no_time_can_hold_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    resp, _ = await _post_report(client, db, 1e300, utc_now())

    assert resp.status_code == 422, resp.text


# -- Hostile report stamps over the wire --------------------------------------


@pytest_asyncio.fixture
async def client(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


HOSTILE_STAMPS: list[Any] = [
    float("inf"),
    float("-inf"),
    float("nan"),
    1e300,
    -1e300,
    2.6e10,  # read as milliseconds by pydantic
    -62135596800,  # datetime.min
    253402300799,  # datetime.max, in seconds
    "9999-12-31T23:59:59.999999-23:59",
    "0001-01-01T00:00:00+23:59",
    "9999-12-31T23:59:59",
    "garbage",
    "",
    True,
    [],
    {},
]


@pytest.mark.parametrize("stamp", HOSTILE_STAMPS, ids=[repr(v) for v in HOSTILE_STAMPS])
async def test_a_hostile_report_stamp_is_answered_and_touches_only_its_agent(
    client: AsyncClient, db: AsyncSession, stamp: Any
) -> None:
    """Accepted (202) or refused (422), never a 500, and no other agent's
    lead is written; a lead written for the sender reads as past the margin."""
    bystander = make_agent(approval_status="active")
    db.add(bystander)
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    body = json.dumps(
        {
            "agent_id": str(agent.id),
            "timestamp": stamp,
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
        allow_nan=True,
    )

    resp = await client.post(
        "/api/v1/agent/reports",
        content=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )

    assert resp.status_code in (202, 422), (resp.status_code, resp.text)
    assert await _lead(db, bystander.id) is None
    if resp.status_code == 202:
        lead = await _lead(db, agent.id)
        assert lead is None or lead > 60


# -- Concurrent reports (real commits) ----------------------------------------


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
            _report(aid, _result(i1, utc_now() - timedelta(minutes=10)), ahead=None),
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
        name = "R1" if cid == c1 else "R2"
        async with worker_db() as s:
            try:
                await CheckResultCoreService.process_agent_report(
                    s,
                    _report(
                        aid,
                        _result(cid, utc_now()),
                        ahead=FAST if fast else timedelta(0),
                    ),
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


async def test_a_busy_agent_row_never_holds_up_a_report(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """Another transaction holds the agent's row for a write (a heartbeat's
    FOR NO KEY UPDATE, which the report's FOR KEY SHARE admission read does
    not wait for). The clock write skips the busy row instead of waiting
    toward the statement timeout; the next report writes it."""
    aid, c1, _ = await _seed(worker_db)
    async with worker_db() as holder:
        await AgentCRUD.lock_without_key(holder, aid)
        async with worker_db() as s:
            out = await asyncio.wait_for(
                CheckResultCoreService.process_agent_report(
                    s,
                    _report(aid, _result(c1, utc_now() + FAST), ahead=FAST),
                    verified_key_hash=None,
                ),
                3,
            )
            await s.commit()
        await holder.rollback()
    assert out["results_failed"] == 1

    async with worker_db() as s:
        await CheckResultCoreService.process_agent_report(
            s, _report(aid, _result(c1, utc_now()), ahead=FAST), verified_key_hash=None
        )
        await s.commit()
    async with worker_db() as s:
        assert await _lead(s, aid) is not None


async def _hammer(
    worker_db: async_sessionmaker[AsyncSession],
    aid: UUID,
    write: Callable[[AsyncSession], Awaitable[bool]],
    seconds: float = 3.0,
) -> dict[str, int]:
    """Four heartbeat-like writers take the agent row FOR NO KEY UPDATE,
    update it and commit, in a loop, beside two writers running `write` under
    a 1 ms lock_timeout: any wait on the row lock in `write` fails. A
    heartbeat's own failure (a database-level deadlock or serialization
    failure between the load's transactions) is counted, never raised: the
    load only has to keep the row busy."""
    stop = time.monotonic() + seconds
    counts = {
        "written": 0,
        "skipped": 0,
        "lock_timeout": 0,
        "other": 0,
        "heartbeat_failed": 0,
    }

    async def heartbeat() -> None:
        while time.monotonic() < stop:
            async with worker_db() as s:
                try:
                    await AgentCRUD.lock_without_key(s, aid)
                    await s.execute(
                        update(Agent)
                        .where(Agent.id == aid)
                        .values(last_seen=utc_now())
                        .execution_options(synchronize_session=False)
                    )
                    await asyncio.sleep(0.002)
                    await s.commit()
                except DBAPIError:
                    await s.rollback()
                    counts["heartbeat_failed"] += 1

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
        return await AgentCRUD.set_clock_ahead(s, aid, 600, utc_now())

    counts = await _hammer(worker_db, aid, record)

    assert counts["lock_timeout"] == 0 and counts["other"] == 0, counts
    assert counts["written"] + counts["skipped"] > 0, counts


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
