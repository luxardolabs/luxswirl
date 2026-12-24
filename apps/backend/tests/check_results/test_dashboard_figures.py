"""The dashboard's figures mean what its guide says they do."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.core.liveness import agent_live
from app.core.percent import shown_percent
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import CheckHealthStatus
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.views.status_view_service import StatusViewService
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy.ext.asyncio import AsyncSession


async def _check(db: AsyncSession, ok: bool, agent: Agent, **fields: Any) -> Check:
    check = make_check(agent_id=agent.id, **fields)
    db.add(check)
    await db.flush()
    db.add(make_check_result(check_id=check.id, agent_id=agent.id, success=ok))
    await db.flush()
    return check


async def _agent(db: AsyncSession, **fields: Any) -> Agent:
    agent = make_agent(**fields)
    db.add(agent)
    await db.flush()
    return agent


@pytest.mark.integration
async def test_agents_reporting_are_the_active_ones_heard_from(
    db: AsyncSession,
) -> None:
    now = utc_now()
    late = now - timedelta(minutes=9)
    fleet = [
        await _agent(db),
        await _agent(db, last_seen=late, heartbeat_interval=300),
        await _agent(db, last_seen=late, heartbeat_interval=30),
        await _agent(db, last_seen=late, heartbeat_interval=None),
        await _agent(db, approval_status="pending"),
        await _agent(db, approval_status="disabled"),
        await _agent(db, approval_status="archived"),
    ]

    summary = await StatusViewService.get_status_summary(db)

    reporting = [
        a for a in fleet if a.approval_status == "active" and agent_live(a, now)
    ]
    assert summary["active_agents"] == len(reporting) == 2


@pytest.mark.integration
async def test_the_success_rate_is_of_the_checks_the_dashboard_lists(
    db: AsyncSession,
) -> None:
    await _check(db, True, await _agent(db))
    await _check(db, False, await _agent(db, approval_status="archived"))

    summary = await StatusViewService.get_status_summary(db)

    assert (summary["total_checks"], summary["overall_success_rate"]) == (1, 100.0)


@pytest.mark.integration
async def test_a_disabled_check_is_unknown_to_every_reader(db: AsyncSession) -> None:
    check = await _check(db, False, await _agent(db), enabled=False)

    summary = await StatusViewService.get_status_summary(db)
    listed = {
        health: (
            (await StatusViewService.get_all_checks_status(db, status=health))[1],
            (await CheckCoreService.list_checks_with_health(db, status=health))[1],
        )
        for health in CheckHealthStatus
    }

    assert summary["down_count"] == 0
    assert listed == {
        CheckHealthStatus.UP: (0, 0),
        CheckHealthStatus.DOWN: (0, 0),
        CheckHealthStatus.UNKNOWN: (1, 1),
    }
    assert await CheckResultCoreService.get_current_results_batch(db, [check.id]) == {}


@pytest.mark.integration
async def test_a_day_with_a_failure_never_reads_100_percent(db: AsyncSession) -> None:
    agent = await _agent(db)
    check = make_check(agent_id=agent.id, interval_seconds=30)
    db.add(check)
    await db.flush()
    now = utc_now()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=n != 100,
            timestamp=now - timedelta(seconds=30 * n),
        )
        for n in range(2800)
    )
    await db.flush()

    [row], _ = await StatusViewService.get_all_checks_status(db, check_ids=[check.id])
    summary = await StatusViewService.get_status_summary(db)

    assert row.uptime_display == "99.9%"
    assert summary["overall_success_rate"] == 99.9


@pytest.mark.unit
@pytest.mark.parametrize(
    ("percent", "digits", "shown"),
    [
        (100.0, 1, 100.0),
        (99.99, 1, 99.9),
        (99.996, 2, 99.99),
        (99.94, 1, 99.9),
        (0.0, 1, 0.0),
        (33.333, 2, 33.33),
    ],
)
def test_only_100_percent_is_shown_as_100(
    percent: float, digits: int, shown: float
) -> None:
    assert shown_percent(percent, digits) == shown
