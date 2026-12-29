"""The history of an agent's runs: each one's start, and whether it stopped cleanly or
went silent, kept without a statement in an ordinary heartbeat."""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_run_model import AgentRun
from app.models.enum_model import AgentRunState
from app.schemas.agent_run_schema import RUNS_KEPT
from app.services.core.agent_core_service import AgentCoreService
from fixtures.agent_runs import (
    HOUR,
    add_agent,
    beat,
    heard_at,
    history,
    keep,
    near,
    stop,
)
from fixtures.envelope import api_body
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.mcp_wire import user_with_token
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic/versions/048_agent_runs.py"


async def test_a_run_begins_and_stops_cleanly(db: AsyncSession) -> None:
    agent, run = await add_agent(db), uuid4()

    await beat(db, agent, run, up=2 * HOUR)
    going = await history(db, agent)
    await stop(db, agent, run, up=2 * HOUR)
    over = await history(db, agent)

    (now_on,), (ended,) = going.runs, over.runs
    assert (now_on.run_id, now_on.state, now_on.ended_at) == (run, "running", None)
    assert near(now_on.started_at, utc_now() - timedelta(hours=2))
    assert going.clean_stop_percent is None
    assert going.average_uptime_seconds is None
    assert ended.state == AgentRunState.STOPPED
    assert near(ended.ended_at, utc_now())
    assert 2 * HOUR <= ended.uptime_seconds < 2 * HOUR + 10
    assert (over.stopped_cleanly, over.went_silent) == (1, 0)
    assert over.clean_stop_percent == 100


async def test_an_ordinary_heartbeat_runs_no_statement_for_it(
    db: AsyncSession,
) -> None:
    agent, run = await add_agent(db), uuid4()
    await beat(db, agent, run)
    # The first after a hold has the run go on again; the next is an ordinary one.
    await AgentCoreService.pause_agent(db, agent.id)
    await AgentCoreService.resume_agent(db, agent.id)
    await beat(db, agent, run, up=10)
    connection = (await db.connection()).sync_connection
    assert connection is not None
    seen: list[str] = []

    def count(*args: Any) -> None:
        seen.append(str(args[2]))

    event.listen(connection, "before_cursor_execute", count)
    try:
        await beat(db, agent, run, up=30)
    finally:
        event.remove(connection, "before_cursor_execute", count)

    assert any("agents" in statement for statement in seen)
    assert [s for s in seen if "agent_runs" in s] == []


async def test_a_run_no_more_is_heard_of_went_silent_when_it_was_last_heard(
    db: AsyncSession,
) -> None:
    """Said as soon as the agent counts as offline, taken back when the same run is
    heard again, and stored when another begins."""
    agent, run = await add_agent(db), uuid4()
    await beat(db, agent, run, up=6 * HOUR)
    last = utc_now() - timedelta(hours=2)
    await heard_at(db, agent, last)

    (silent,) = (await history(db, agent)).runs
    assert (silent.state, near(silent.ended_at, last)) == ("silent", True)

    await beat(db, agent, run, up=6 * HOUR)
    assert [r.state for r in (await history(db, agent)).runs] == ["running"]

    await heard_at(db, agent, last)
    await beat(db, agent, uuid4(), up=60)
    after = await history(db, agent)
    newer, older = after.runs
    assert (newer.state, older.state) == ("running", "silent")
    assert near(older.ended_at, last)
    assert (after.stopped_cleanly, after.went_silent) == (0, 1)
    assert after.clean_stop_percent == 0
    assert after.average_uptime_seconds == older.uptime_seconds


async def test_a_heartbeat_read_late_takes_no_clean_stop_back(
    db: AsyncSession,
) -> None:
    """One of the run before, read after the next one began."""
    agent, first, second = await add_agent(db), uuid4(), uuid4()
    await beat(db, agent, first, up=600)
    await stop(db, agent, first, up=600)
    # Its stop said again, as an agent does when what it holds changed.
    await stop(db, agent, first, up=605)
    await beat(db, agent, second)
    await beat(db, agent, first, up=590)
    await beat(db, agent, second, up=5)

    runs = {r.run_id: r.state for r in (await history(db, agent)).runs}

    assert runs == {first: "stopped", second: "running"}


async def test_two_processes_of_one_agent_make_two_runs_not_one_a_heartbeat(
    db: AsyncSession,
) -> None:
    agent, one, other = await add_agent(db), uuid4(), uuid4()
    for _ in range(4):
        await beat(db, agent, one, up=100)
        await beat(db, agent, other, up=50)

    runs = {r.run_id for r in (await history(db, agent)).runs}

    assert runs == {one, other}


async def test_an_agent_that_names_no_run_makes_a_row_a_stop_at_most(
    db: AsyncSession,
) -> None:
    """An agent from before a heartbeat named its run names it only as it stops."""
    agent = await add_agent(db)
    for _ in range(3):
        await beat(db, agent, None, up=100)
    assert (await history(db, agent)).runs == []

    stopping = uuid4()
    await stop(db, agent, stopping, up=3 * HOUR)
    for _ in range(3):
        await beat(db, agent, None)

    (ended,) = (await history(db, agent)).runs
    assert (ended.run_id, ended.state) == (stopping, "stopped")
    assert ended.uptime_seconds >= 3 * HOUR


async def test_an_older_release_put_in_its_place_ends_the_run(
    db: AsyncSession,
) -> None:
    agent, run = await add_agent(db), uuid4()
    await beat(db, agent, run)
    for _ in range(3):
        await beat(db, agent, None)

    assert [r.state for r in (await history(db, agent)).runs] == ["silent"]


async def test_the_newest_runs_are_kept_and_go_with_the_agent(
    db: AsyncSession,
) -> None:
    agent, beside = await add_agent(db), await add_agent(db)
    await beat(db, beside, uuid4())
    await keep(
        db,
        agent,
        *((AgentRunState.SILENT, n + 1, n + 0.5) for n in range(1, RUNS_KEPT + 1)),
    )
    newest = uuid4()

    await beat(db, agent, newest)

    kept = await history(db, agent, limit=3)
    assert kept.runs_kept == RUNS_KEPT
    assert kept.runs[0].run_id == newest
    assert len(kept.runs) == 3
    assert kept.went_silent == RUNS_KEPT - 1
    assert (await history(db, beside)).runs_kept == 1

    await AgentCoreService.delete_agent(db, agent.id, actor_is_admin=True)
    left = await db.scalar(select(func.count()).select_from(AgentRun))
    assert left == 1


async def test_an_uptime_no_process_has_is_no_error(db: AsyncSession) -> None:
    agent = await add_agent(db)

    await beat(db, agent, uuid4(), up=2**31 - 1)
    await beat(db, agent, uuid4(), up=None)

    assert len((await history(db, agent)).runs) == 2


@pytest_asyncio.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def test_the_admin_api_and_mcp_give_the_same_history(
    api: AsyncClient, db: AsyncSession
) -> None:
    agent = await add_agent(db, last_seen=utc_now())
    await keep(
        db,
        agent,
        (AgentRunState.STOPPED, 30, 20),
        (AgentRunState.SILENT, 20, 18),
        (AgentRunState.UNKNOWN, 17, 10),
        (AgentRunState.STOPPED, 9, 6),
        (AgentRunState.RUNNING, 5, 0),
    )
    _, token = await user_with_token(db, "viewer", ["*:read"])
    headers = {"Authorization": f"Bearer {token}"}
    url = f"/api/v1/admin/agents/{agent.id}/runs"

    answer = await api.get(url, params={"limit": 2}, headers=headers)
    unknown = await api.get(f"/api/v1/admin/agents/{uuid4()}/runs", headers=headers)
    too_many = await api.get(url, params={"limit": 201}, headers=headers)
    async with mcp_client((await make_mcp_token(db, "viewer", ["*:read"]))[1]) as mcp:
        told = await mcp.call("get_agent_runs", {"agent_id": str(agent.id), "limit": 2})
        refused = await mcp.refused(
            "get_agent_runs", {"agent_id": str(agent.id), "limit": 0}
        )

    assert answer.status_code == 200
    body = api_body(answer)
    assert [run["state"] for run in body["runs"]] == ["running", "stopped"]
    assert (body["runs_kept"], body["stopped_cleanly"], body["went_silent"]) == (
        5,
        2,
        1,
    )
    assert body["clean_stop_percent"] == 66.7
    assert body["average_uptime_seconds"] == 5 * HOUR
    assert (unknown.status_code, too_many.status_code) == (404, 422)
    # The run that goes on has lasted a moment longer.
    for one, other in zip(told["runs"], body["runs"], strict=True):
        assert {**one, "uptime_seconds": 0} == {**other, "uptime_seconds": 0}
    assert "limit" in refused


async def test_the_panel_draws_the_runs_and_says_each_in_words(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db, last_seen=utc_now(), agent_name="edge-runs")
    await keep(
        db,
        agent,
        (AgentRunState.STOPPED, 24 * 60, 24 * 50),
        (AgentRunState.SILENT, 24 * 40, 24 * 20),
        (AgentRunState.UNKNOWN, 24 * 15, 24 * 10),
        (AgentRunState.STOPPED, 24 * 8, 24 * 7),
        (AgentRunState.RUNNING, 24 * 5, 0),
    )
    async with web_client_as(db, "viewer") as web:
        card = (await web.get("/agents")).text
        panel = await web.get(f"/agents/{agent.id}/runs")
        gone = await web.get(f"/agents/{uuid4()}/runs")

    assert f'hx-get="/agents/{agent.id}/runs"' in card
    assert panel.status_code == 200
    for said in (
        "Running for",
        "Stopped cleanly",
        "Went silent",
        "Not known: it was held out, or the server was being upgraded",
        "2 of 3",
    ):
        assert said in panel.text
    # The month's four runs, one begun before it, and the time after each that ended.
    assert panel.text.count('data-stretch="running"') == 4
    for kind in ("silent", "unknown", "stopped"):
        assert panel.text.count(f'data-stretch="{kind}"') == 1
    assert gone.status_code == 404


async def test_the_panel_of_many_runs_and_of_none(db: AsyncSession) -> None:
    looping = await add_agent(db, last_seen=utc_now())
    await keep(
        db,
        looping,
        *((AgentRunState.SILENT, n + 0.9, n + 0.1) for n in range(1, 31)),
    )
    fresh = await add_agent(db)
    begun = await add_agent(db)
    await beat(db, begun, uuid4())
    async with web_client_as(db, "viewer") as web:
        many = (await web.get(f"/agents/{looping.id}/runs")).text
        none = (await web.get(f"/agents/{fresh.id}/runs")).text
        one = (await web.get(f"/agents/{begun.id}/runs")).text

    assert "Newest 20 of 30 runs" in many and "Last run" in many
    assert "No run is recorded yet" in none and "data-stretch" not in none
    assert "Runs (1)" in one and "Clean stops" in one


async def test_the_migration_records_the_run_each_agent_is_in(
    db: AsyncSession,
) -> None:
    run, last = uuid4(), utc_now() - timedelta(seconds=20)
    on = await add_agent(db, agent_run_id=str(run), uptime_seconds=HOUR, last_seen=last)
    no_uptime = await add_agent(db, agent_run_id=str(uuid4()), uptime_seconds=None)
    # Its host's clock was wrong as it started.
    misdated = await add_agent(
        db, agent_run_id=str(uuid4()), uptime_seconds=365 * 24 * HOUR
    )
    await add_agent(db, agent_run_id=str(uuid4()), status="offline")
    await add_agent(db, agent_run_id="not-a-uuid")
    await add_agent(db)
    spec = importlib.util.spec_from_file_location("rev", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def run_step(session: Any, step: str) -> bool:
        with Operations.context(MigrationContext.configure(session.connection())):
            getattr(revision, step)()
        return inspect(session.connection()).has_table("agent_runs")

    assert not await db.run_sync(run_step, "downgrade")
    assert await db.run_sync(run_step, "upgrade")
    stored = (await db.scalars(select(AgentRun))).all()

    assert {r.agent_id for r in stored} == {on.id, no_uptime.id, misdated.id}
    (first,) = (r for r in stored if r.agent_id == on.id)
    assert (first.run_id, first.state) == (run, AgentRunState.RUNNING)
    assert first.started_at == last - timedelta(hours=1)
    (year,) = (r for r in stored if r.agent_id == misdated.id)
    assert year.started_at == misdated.created_at
    # Its next heartbeat goes on with the run.
    await beat(db, on, run, up=HOUR + 20)
    assert [r.state for r in (await history(db, on)).runs] == ["running"]
