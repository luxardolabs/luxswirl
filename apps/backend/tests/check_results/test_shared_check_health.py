"""The health of a check several agents run follows the alerts' rule wherever
it is shown: down while any agent that runs it now has a failing latest result
within the silence threshold, up when every one succeeds."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import CheckHealthStatus
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.views.status_view_service import StatusViewService
from app.shared.agent_protocol import FEATURE_ACCEPTED_STATUSES
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

UP, DOWN, UNKNOWN = (
    CheckHealthStatus.UP,
    CheckHealthStatus.DOWN,
    CheckHealthStatus.UNKNOWN,
)


async def _shared(
    db: AsyncSession, mode: str, agents: int = 2, **check: Any
) -> tuple[Check, list[Agent]]:
    """A check of `mode` over its agents; a distribute check's owner first."""
    made = [make_agent() for _ in range(agents)]
    db.add_all(made)
    await db.flush()
    row = make_check(
        agent_id=made[0].id,
        assignment_mode=mode,
        agent_selector=(
            {"agent_ids": [a.agent_name for a in made]} if mode != "manual" else None
        ),
        **check,
    )
    db.add(row)
    await db.flush()
    if mode == "distribute":
        made.sort(
            key=lambda agent: AgentAssignmentCoreService._hrw_score(row, agent),
            reverse=True,
        )
    return row, made


async def _ran(
    db: AsyncSession, check: Check, who: Agent, ok: bool, ago: float
) -> None:
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=who.id,
            success=ok,
            timestamp=utc_now() - timedelta(seconds=ago),
        )
    )
    await db.flush()


async def _everywhere(db: AsyncSession, check_id: UUID) -> set[CheckHealthStatus]:
    """The check's health at every reader: its row on the dashboard and the
    status pages, the batch the admin API reads a single check and its
    dependents by, the admin list, and each reader's status filter."""

    def read(success: bool | None) -> CheckHealthStatus:
        return UNKNOWN if success is None else UP if success else DOWN

    [row], _ = await StatusViewService.get_all_checks_status(db, check_ids=[check_id])
    batch = await CheckResultCoreService.get_current_results_batch(db, [check_id])
    current = batch.get(check_id)
    seen = {row.health, read(current.success if current else None)}
    listed, _ = await CheckCoreService.list_checks_with_health(db, limit=1000)
    seen |= {read(ok) for check, ok, _, _ in listed if check.id == check_id}
    for health in (UP, DOWN, UNKNOWN):
        rows, _ = await StatusViewService.get_all_checks_status(db, status=health)
        listed, _ = await CheckCoreService.list_checks_with_health(
            db, status=health, limit=1000
        )
        if check_id in {r.check_id for r in rows}:
            seen.add(health)
        if check_id in {check.id for check, _, _, _ in listed}:
            seen.add(health)
    return seen


@pytest.mark.parametrize("last", ["failing", "healthy"])
async def test_a_replicate_check_is_down_while_any_agent_fails(
    db: AsyncSession, last: str
) -> None:
    check, (a, b) = await _shared(db, "replicate")
    await _ran(db, check, a, False, 40 if last == "healthy" else 20)
    await _ran(db, check, b, True, 30)
    assert await _everywhere(db, check.id) == {DOWN}

    await _ran(db, check, a, True, 10)
    assert await _everywhere(db, check.id) == {UP}


async def test_a_failing_result_past_the_silence_threshold_decides_nothing(
    db: AsyncSession,
) -> None:
    check, (a, b) = await _shared(db, "replicate")
    await _ran(db, check, a, False, 600)
    await _ran(db, check, b, True, 30)

    assert await _everywhere(db, check.id) == {UP}


@pytest.mark.parametrize("ahead", [None, 290], ids=["control", "pool-agent-posts"])
async def test_a_pool_agent_never_decides_a_check_it_does_not_run(
    db: AsyncSession, ahead: int | None
) -> None:
    check, (owner, other) = await _shared(db, "distribute")
    if ahead is not None:
        await _ran(db, check, other, True, -ahead)
    await _ran(db, check, owner, False, 5)

    assert await _everywhere(db, check.id) == {DOWN}


async def test_an_agent_too_old_to_judge_a_check_does_not_decide_it(
    db: AsyncSession,
) -> None:
    """A check with accepted statuses is served to the agents that know them."""
    check, (a, b) = await _shared(
        db,
        "replicate",
        check_type="http",
        check_config={"accepted_statuses": ["2xx"]},
    )
    b.features = [FEATURE_ACCEPTED_STATUSES]
    await _ran(db, check, a, False, 20)
    await _ran(db, check, b, True, 30)

    assert await _everywhere(db, check.id) == {UP}


async def test_a_distribute_check_follows_its_stand_in(db: AsyncSession) -> None:
    check, (owner, other) = await _shared(db, "distribute")
    await _ran(db, check, owner, False, 60)
    await _ran(db, check, other, True, 30)
    owner.last_seen = utc_now() - timedelta(hours=2)
    await db.flush()

    assert await _everywhere(db, check.id) == {UP}


@pytest.mark.parametrize("last", [UP, DOWN])
@pytest.mark.parametrize("moved", ["away", "back"])
async def test_a_distribute_check_keeps_its_health_through_a_move(
    db: AsyncSession, last: CheckHealthStatus, moved: str
) -> None:
    """Its new agent has reported nothing recent yet: the last one's newest
    result stands, and a result of the new agent's ends that."""
    check, (owner, other) = await _shared(db, "distribute")
    former, runs = (owner, other) if moved == "away" else (other, owner)
    if moved == "away":
        owner.status = "offline"
    await _ran(db, check, former, last is DOWN, 80)
    await _ran(db, check, former, last is UP, 20)
    await _ran(db, check, runs, last is DOWN, 600)
    assert await _everywhere(db, check.id) == {last}

    await _ran(db, check, runs, last is DOWN, 30)
    assert await _everywhere(db, check.id) == {UP if last is DOWN else DOWN}


async def test_a_moved_check_is_as_the_newest_of_its_pool_says(
    db: AsyncSession,
) -> None:
    """By the server's clock: a slow agent's stamps are read forward."""
    check, (owner, second, third) = await _shared(db, "distribute", agents=3)
    owner.status = "offline"
    second.last_seen = utc_now() - timedelta(hours=2)
    second.clock_behind_seconds = 300
    await _ran(db, check, owner, False, 60)
    await _ran(db, check, second, True, 310)
    assert await _everywhere(db, check.id) == {UP}

    await _ran(db, check, owner, False, 5)
    assert await _everywhere(db, check.id) == {DOWN}


async def test_a_moved_check_nobody_reports_any_more_reads_unknown(
    db: AsyncSession,
) -> None:
    check, (owner, other) = await _shared(db, "distribute")
    await _ran(db, check, owner, True, 600)
    await _ran(db, check, other, True, 500)
    assert await _everywhere(db, check.id) == {UNKNOWN}


@pytest.mark.parametrize("gone", ["paused", "archived", "unselected"])
async def test_an_agent_that_left_a_check_does_not_hold_it_down(
    db: AsyncSession, gone: str
) -> None:
    check, (a, b) = await _shared(db, "replicate")
    await _ran(db, check, a, False, 20)
    await _ran(db, check, b, True, 30)
    if gone == "unselected":
        check.agent_selector = {"agent_ids": [b.agent_name]}
    else:
        a.approval_status = gone
    await db.flush()

    assert await _everywhere(db, check.id) == {UP}


@pytest.mark.parametrize("slow_by", [0, 300], ids=["right-clock", "slow-clock"])
async def test_a_slow_clock_does_not_read_as_silence(
    db: AsyncSession, slow_by: int
) -> None:
    check, (agent,) = await _shared(db, "manual", agents=1)
    agent.clock_behind_seconds = slow_by or None
    await _ran(db, check, agent, True, 10 + slow_by)
    assert await _everywhere(db, check.id) == {UP}


async def test_a_slow_clocked_agent_that_stopped_reads_unknown(
    db: AsyncSession,
) -> None:
    check, (agent,) = await _shared(db, "manual", agents=1)
    agent.clock_behind_seconds = 300
    await _ran(db, check, agent, True, 600)

    assert await _everywhere(db, check.id) == {UNKNOWN}


async def test_the_header_counts_checks_as_the_rows_show_them(
    db: AsyncSession,
) -> None:
    before = await CheckResultCoreService.get_status_summary_data(db)
    shared, (a, b) = await _shared(db, "replicate")
    await _ran(db, shared, a, False, 40)
    await _ran(db, shared, b, True, 30)
    hourly, (agent,) = await _shared(db, "manual", agents=1, interval_seconds=3600)
    await _ran(db, hourly, agent, True, 3000)
    off, (agent,) = await _shared(db, "manual", agents=1, enabled=False)
    await _ran(db, off, agent, True, 10)
    after = await CheckResultCoreService.get_status_summary_data(db)

    assert after["down_count"] - before["down_count"] == 1
    assert after["up_count"] - before["up_count"] == 1
    assert after["enabled_checks"] - before["enabled_checks"] == 2


@pytest.mark.parametrize("status", [None, UP])
async def test_the_statements_do_not_grow_with_the_checks(
    db: AsyncSession, status: CheckHealthStatus | None
) -> None:
    async def statements() -> int:
        connection = (await db.connection()).sync_connection
        assert connection is not None
        seen: list[str] = []

        def count(*args: Any) -> None:
            seen.append(str(args[2]))

        db.expunge_all()
        event.listen(connection, "before_cursor_execute", count)
        try:
            await CheckCoreService.list_checks_with_health(db, status=status, limit=500)
            await StatusViewService.get_all_checks_status(db, status=status)
        finally:
            event.remove(connection, "before_cursor_execute", count)
        return len(seen)

    async def add(checks: int) -> None:
        for mode in ("replicate", "distribute") * checks:
            check, agents = await _shared(db, mode)
            for agent in agents:
                await _ran(db, check, agent, True, 10)

    await add(1)
    few = await statements()
    await add(10)
    # One more agent-and-relations load at most, never one per check.
    assert await statements() <= few + 1


async def test_no_check_and_no_agent_reads_as_nothing(db: AsyncSession) -> None:
    assert await CheckResultCoreService.get_current_results_batch(db, []) == {}
    check, _ = await _shared(db, "replicate", agents=1)
    check.agent_selector = {"agent_ids": ["nobody"]}
    await db.flush()
    assert await CheckResultCoreService.get_current_results_batch(db, [check.id]) == {}
