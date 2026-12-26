"""A Prometheus series belongs to the agent, and the check, that wrote it: it goes when
that agent takes another name or stops running the check, and says one figure."""

from __future__ import annotations

from typing import Any

import pytest
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

collector = MetricsCollectorCoreService


def _samples(**labels: str) -> dict[str, float]:
    """Each series with these labels, by its name and `code` when it has one."""
    return {
        " ".join([sample.name, *filter(None, [sample.labels.get("code")])]): (
            sample.value
        )
        for family in registry.collect()
        for sample in family.samples
        if all(sample.labels.get(key) == value for key, value in labels.items())
    }


async def _agent(db: AsyncSession, **fields: Any) -> Agent:
    row = make_agent(**fields)
    db.add(row)
    await db.flush()
    return row


def _report(
    check: Check, agent: Agent, metrics: dict[str, Any] | None = None, **fields: Any
) -> None:
    result = make_check_result(check_id=check.id, agent_id=agent.id, **fields)
    if metrics is not None:
        result.set_metrics(metrics)
    collector.update_check_result(result, check, agent)


async def _reported(
    db: AsyncSession,
    agent: Agent,
    metrics: dict[str, Any] | None = None,
    *,
    status: int | None = None,
    **fields: Any,
) -> Check:
    check = make_check(agent_id=agent.id, **fields)
    db.add(check)
    await db.flush()
    _report(check, agent, metrics, http_status_code=status)
    return check


def _reads(agent: Agent) -> None:
    """A heartbeat's figure, as the collector takes it."""
    collector.update_agent_metrics(_beat_of(agent, cpu_percent=71.0), agent)


def _beat_of(agent: Agent, **figures: Any) -> AgentMetric:
    return AgentMetric(agent_id=agent.id, **figures)


# ── The agent a series names ────────────────────────────────────────────────


@pytest.mark.parametrize("taken", [False, True], ids=["control", "name-taken"])
async def test_a_renamed_agents_series_are_not_its_successors(
    db: AsyncSession, taken: bool
) -> None:
    """The old host is renamed and the new one takes its name between two scrapes."""
    old, new = await _agent(db), await _agent(db)
    name = str(old.agent_name)
    check = await _reported(db, old)
    _reads(old)
    await collector.refresh_agent_status(db)
    assert _samples(check=check.display_name)
    assert _samples(agent=name)["luxswirl_agent_cpu_percent"] == 71

    old.agent_name = f"{name}-old"
    await db.flush()
    if taken:
        new.agent_name = name
        await db.flush()
    await collector.refresh_agent_status(db)

    assert _samples(check=check.display_name) == {}
    # What the scrape reads of the new one's own row, none of the old one's figures.
    own = {"up", "last_seen", "stored_reports"}
    assert set(_samples(agent=name)) == (
        {f"luxswirl_agent_{each}" for each in own} if taken else set()
    )


@pytest.mark.parametrize("read", ["get_liveness_rows", "list_series_names"])
async def test_a_first_report_during_a_scrape_keeps_its_series(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The scrape's reads do not know the check, nor its agent, made after them."""
    await _reported(db, await _agent(db))
    crud = AgentCRUD if read == "get_liveness_rows" else CheckCRUD
    real, made = getattr(crud, read), []

    async def then_a_report(session: AsyncSession) -> Any:
        rows = await real(session)
        agent = await _agent(db, agent_name="late-agent")
        _reads(agent)
        made.append(await _reported(db, agent, display_name="late-check"))
        return rows

    monkeypatch.setattr(crud, read, then_a_report)
    await collector.refresh_agent_status(db)

    assert made
    assert _samples(agent="late-agent", check="late-check")
    assert _samples(agent="late-agent")["luxswirl_agent_cpu_percent"] == 71.0


async def test_a_successors_own_figures_stay(db: AsyncSession) -> None:
    """It reported under the name before the scrape that sees the change."""
    old, new = await _agent(db), await _agent(db)
    name = str(old.agent_name)
    collector.update_agent_metrics(
        _beat_of(old, cpu_percent=71.0, memory_mb=9.0, checks_executed=500), old
    )
    collector.count_agent_errors(_beat_of(old, errors_count=3), old)
    old.agent_name = f"{name}-old"
    await db.flush()
    new.agent_name = name
    await db.flush()
    collector.update_agent_metrics(_beat_of(new, cpu_percent=5.0), new)
    collector.count_agent_errors(_beat_of(new, errors_count=1), new)
    for _ in range(2):
        await collector.refresh_agent_status(db)
        seen = _samples(agent=name)
        assert seen["luxswirl_agent_cpu_percent"] == 5
        assert seen["luxswirl_agent_errors_total"] == 1
        assert "luxswirl_agent_memory_mb" not in seen
        assert "luxswirl_agent_checks_executed_total" not in seen


# ── The agents that run a check ─────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["manual", "replicate", "distribute"])
@pytest.mark.parametrize("how", ["selector", "paused"])
async def test_a_check_that_leaves_an_agent_drops_its_series(
    db: AsyncSession, mode: str, how: str
) -> None:
    """A manual check, whose agent alone runs it, is the control."""
    first, second = await _agent(db), await _agent(db)
    names = [str(first.agent_name), str(second.agent_name)]
    placed: dict[str, Any] = (
        {}
        if mode == "manual"
        else {"assignment_mode": mode, "agent_selector": {"agent_ids": names[:1]}}
    )
    check = await _reported(db, first, **placed)
    await collector.refresh_agent_status(db)
    assert _samples(agent=names[0], check=check.display_name)

    if how == "paused":
        await AgentCoreService.pause_agent(db, first.id)
    elif mode == "manual":
        check.agent_id = second.id
    else:
        check.agent_selector = {"agent_ids": names[1:]}
    await db.flush()
    if how == "selector":
        _report(check, second)
    await collector.refresh_agent_status(db)

    # A paused agent still has its manual checks: its own state says it is held.
    kept = mode == "manual" and how == "paused"
    assert bool(_samples(agent=names[0], check=check.display_name)) is kept
    if how == "selector":
        assert _samples(agent=names[1], check=check.display_name)


async def test_a_replicated_check_keeps_each_agents_series(db: AsyncSession) -> None:
    agents = [await _agent(db, tags=["prod"]) for _ in range(3)]
    check = await _reported(
        db,
        agents[0],
        assignment_mode="replicate",
        agent_selector={"tags": ["prod"]},
        enabled=False,
    )
    for agent in agents[1:]:
        _report(check, agent)
    agents[2].tags = ["dev"]
    await db.flush()
    await collector.refresh_agent_status(db)
    assert [
        bool(_samples(agent=str(agent.agent_name), check=check.display_name))
        for agent in agents
    ] == [True, True, False]


async def test_a_scrape_reads_as_many_statements_however_many_checks(
    db: AsyncSession,
) -> None:
    agent = await _agent(db, tags=["prod"])

    async def scrape() -> int:
        connection = (await db.connection()).sync_connection
        assert connection is not None
        seen: list[str] = []

        def count(*args: Any) -> None:
            seen.append(str(args[2]))

        event.listen(connection, "before_cursor_execute", count)
        try:
            await collector.refresh_agent_status(db)
        finally:
            event.remove(connection, "before_cursor_execute", count)
        return len(seen)

    counts = []
    for more in (1, 30):
        for n in range(more):
            await _reported(
                db,
                agent,
                assignment_mode="replicate",
                agent_selector={"tags": ["prod"], "n": n},
            )
        counts.append(await scrape())
    assert counts[0] == counts[1] <= 5


# ── What a series says ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("then", "codes"),
    [
        (500, {"luxswirl_check_http_status_code 500": 1}),
        (200, {"luxswirl_check_http_status_code 200": 1}),
        # No answer: the last run had no status at all.
        (None, {}),
    ],
    ids=["control", "another", "none"],
)
async def test_an_http_check_says_its_last_runs_status_alone(
    db: AsyncSession, then: int | None, codes: dict[str, float]
) -> None:
    agent = await _agent(db)
    check = await _reported(
        db, agent, check_type="http", target="https://a.test", status=500
    )
    _report(check, agent, http_status_code=then)
    seen = _samples(check=check.display_name)
    assert {k: v for k, v in seen.items() if "status_code" in k} == codes
    assert seen["luxswirl_check_up"] == 1


@pytest.mark.parametrize("value", [5, None, "x", [1], {}, 10**400], ids=str)
@pytest.mark.parametrize(
    ("kind", "figure", "series", "read"),
    [
        ("dns", "ttl", "dns_ttl", 5),
        ("dns", "record_count", "dns_record_count", 5),
        ("postgres", "connection_latency_ms", "db_connection_latency_seconds", 0.005),
        ("postgres", "query_latency_ms", "db_query_latency_seconds", 0.005),
        ("mysql", "row_count", "db_row_count", 5),
    ],
)
async def test_a_figure_that_is_no_number_is_skipped_and_the_rest_read(
    db: AsyncSession, value: object, kind: str, figure: str, series: str, read: float
) -> None:
    agent = await _agent(db)
    fine = {"ttl": 1, "row_count": 1, "connection_latency_ms": 1}
    check = await _reported(
        db, agent, {kind: {**fine, figure: value}}, check_type=kind, target="a.test"
    )
    seen = _samples(check=check.display_name)
    assert seen["luxswirl_check_up"] == 1
    assert seen.get(f"luxswirl_check_{series}") == (read if value == 5 else None)
    others = {"dns": {"dns_ttl"}, "mysql": {"db_row_count"}}.get(kind, set())
    others |= set() if kind == "dns" else {"db_connection_latency_seconds"}
    assert {f"luxswirl_check_{name}" for name in others - {series}} <= set(seen)
    await db.delete(check)
    await db.flush()
    await collector.refresh_agent_status(db)
    assert _samples(check=check.display_name) == {}


@pytest.mark.parametrize("section", [5, None, "ttl", ["ttl"]], ids=str)
async def test_a_section_that_is_no_object_is_skipped(
    db: AsyncSession, section: object
) -> None:
    agent = await _agent(db)
    check = await _reported(
        db, agent, {"dns": section}, check_type="dns", target="a.test"
    )
    assert _samples(check=check.display_name)["luxswirl_check_up"] == 1
