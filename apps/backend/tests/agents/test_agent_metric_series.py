"""The Prometheus series an agent's heartbeats and results write.

An agent sends its running totals, so a counter reads what the agent counted,
never a sum of totals; and a series goes when the agent or check it names does.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.main import app
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.agent_schema import AgentHeartbeat
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from app.services.views.agents_view_service import checks_run_between
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

collector = MetricsCollectorCoreService


def _value(series: str, **labels: str) -> float | None:
    return registry.get_sample_value(series, labels)


def _series_naming(label: str, value: str) -> set[str]:
    """Every series exported with `label` set to `value`."""
    return {
        sample.name
        for family in registry.collect()
        for sample in family.samples
        if sample.labels.get(label) == value
    }


@pytest_asyncio.fixture
async def agent(db: AsyncSession) -> Agent:
    row = make_agent()
    db.add(row)
    await db.flush()
    return row


async def _beat(db: AsyncSession, agent_id: UUID, **figures: Any) -> None:
    await AgentCoreService.update_from_heartbeat(
        db,
        agent_id,
        AgentHeartbeat(agent_id=agent_id, timestamp=utc_now(), **figures),
    )


def _totals(name: str) -> list[float | None]:
    return [
        _value(f"luxswirl_agent_checks_{kind}_total", agent=name)
        for kind in ("executed", "succeeded", "failed")
    ]


async def test_a_counter_reads_the_agents_own_total(
    db: AsyncSession, agent: Agent
) -> None:
    name = str(agent.agent_name)
    seen = []
    # The third beat: an idle agent. The last: the agent restarted.
    for done in (100, 110, 110, 5):
        await _beat(
            db,
            agent.id,
            checks_executed_count=done,
            checks_succeeded_count=done - 1,
            checks_failed_count=1,
        )
        seen.append(_totals(name))
    assert seen == [[100, 99, 1], [110, 109, 1], [110, 109, 1], [5, 4, 1]]
    assert "# TYPE luxswirl_agent_checks_executed_total counter" in (
        collector.generate().decode()
    )


async def test_a_server_restart_adds_nothing_again(
    db: AsyncSession, agent: Agent
) -> None:
    name = str(agent.agent_name)
    db.add(
        AgentMetric(
            agent_id=agent.id, timestamp=utc_now(), checks_executed=100, errors_count=3
        )
    )
    await db.flush()
    await collector.rebuild_from_database(db)
    assert _value("luxswirl_agent_checks_executed_total", agent=name) == 100
    assert _value("luxswirl_agent_errors_total", agent=name) is None
    await _beat(db, agent.id, checks_executed_count=101, errors_since_last_heartbeat=2)
    assert _value("luxswirl_agent_checks_executed_total", agent=name) == 101
    assert _value("luxswirl_agent_errors_total", agent=name) == 2


async def _writes_every_series(db: AsyncSession, agent: Agent) -> Check:
    check = make_check(agent_id=agent.id, check_type="http", target="https://a.test/x")
    db.add(check)
    await db.flush()
    collector.update_check_result(
        make_check_result(check_id=check.id, agent_id=agent.id, http_status_code=200),
        check,
        agent,
    )
    await _beat(
        db,
        agent.id,
        cpu_percent=9,
        memory_mb=9,
        queue_max_size=9,
        checks_executed_count=9,
        errors_since_last_heartbeat=1,
        warnings_since_last_heartbeat=1,
    )
    await collector.refresh_agent_status(db)
    return check


@pytest.mark.parametrize("how", ["delete", "archive", "rename"])
async def test_a_gone_agents_series_go(
    db: AsyncSession, agent: Agent, how: str
) -> None:
    name = str(agent.agent_name)
    kept = make_agent()
    db.add(kept)
    await db.flush()
    await _writes_every_series(db, agent)
    await _writes_every_series(db, kept)
    before = _series_naming("agent", name)
    assert {"luxswirl_agent_cpu_percent", "luxswirl_check_http_status_code"} <= before

    if how == "delete":
        await AgentCoreService.delete_agent(db, agent.id, actor_is_admin=True)
    elif how == "archive":
        await AgentCoreService.archive_agent(db, agent.id)
    else:
        agent.agent_name = f"{name}-renamed"
        await db.flush()
    await collector.refresh_agent_status(db)

    assert _series_naming("agent", name) == set()
    assert _series_naming("agent", str(kept.agent_name)) == before


@pytest.mark.parametrize("how", ["delete", "rename", "move", "retarget"])
async def test_a_gone_checks_series_go(
    db: AsyncSession, agent: Agent, how: str
) -> None:
    check = await _writes_every_series(db, agent)
    beside = make_check(agent_id=agent.id)
    db.add(beside)
    await db.flush()
    collector.update_check_result(
        make_check_result(check_id=beside.id, agent_id=agent.id), beside, agent
    )
    name = check.display_name
    assert _series_naming("check", name)

    if how == "delete":
        await db.delete(check)
    elif how == "rename":
        check.display_name = f"{name}-renamed"
    elif how == "move":
        other = make_agent()
        db.add(other)
        await db.flush()
        check.agent_id = other.id
    else:
        check.target = "https://b.test/x"
    await db.flush()
    if how == "retarget":
        collector.update_check_result(
            make_check_result(check_id=check.id, agent_id=agent.id), check, agent
        )
    await collector.refresh_agent_status(db)

    assert "luxswirl_check_up" in _series_naming("check", beside.display_name)
    if how == "retarget":
        assert _series_naming("target", "https://a.test") == set()
        assert "luxswirl_check_up" in _series_naming("target", "https://b.test")
    else:
        assert _series_naming("check", name) == set()


# ── The Checks Executed sparkline ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("totals", "runs"),
    [
        ([], []),
        ([10_000], [None]),
        ([10_000, 10_003, 10_003], [None, 3, 0]),
        # The agent restarted: its total is what it has run since.
        ([10_000, 4, 6], [None, 4, 2]),
        # A beat with no total says nothing; the next counts from the last known.
        ([10, None, 15], [None, None, 5]),
    ],
)
def test_checks_run_between_beats(
    totals: list[int | None], runs: list[int | None]
) -> None:
    assert checks_run_between(totals) == runs


@pytest_asyncio.fixture
async def page(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c


@pytest.mark.parametrize("samples", [5, 399])
async def test_the_sparkline_ends_at_the_newest_beat(
    db: AsyncSession, page: AsyncClient, agent: Agent, samples: int
) -> None:
    """One check a beat, and 7 in the last; past 200 samples they are bucketed."""
    now = utc_now()
    db.add_all(
        AgentMetric(
            agent_id=agent.id,
            timestamp=now - timedelta(seconds=10 * (samples - n)),
            checks_executed=10_000 + n + (6 if n == samples - 1 else 0),
        )
        for n in range(samples)
    )
    await db.flush()
    text = (await page.get("/agents")).text.split("Checks Executed</p>")[1]
    figures = " ".join(re.sub(r"<svg.*?</svg>", "", text, flags=re.DOTALL).split())
    figures = figures[:900]
    # Bucketed, the last beat is a bucket of its own.
    assert ">7</p>" in figures, figures
    assert "max 7 " in figures, figures
