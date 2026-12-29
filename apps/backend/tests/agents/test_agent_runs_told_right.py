"""How a run ended stays told right when the agent is held out, when its host's clock was
wrong as it started, and when an earlier release went on after the migration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from app import main
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.agent_run_model import AgentRun
from app.models.enum_model import AgentApprovalStatus, AgentStatus
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.agent_run_core_service import AgentRunCoreService
from fixtures.agent_runs import (
    HOUR,
    add_agent,
    beat,
    heard_at,
    history,
    near,
    stop,
)
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

YEAR = 365 * 24 * HOUR
Act = Callable[[AsyncSession, Any], Awaitable[object]]
# Each way the server comes to refuse an agent, and the way back to active.
HELD: dict[str, tuple[Act, tuple[Act, ...]]] = {
    "paused": (AgentCoreService.pause_agent, (AgentCoreService.resume_agent,)),
    "disabled": (AgentCoreService.disable_agent, (AgentCoreService.enable_agent,)),
    "archived": (
        AgentCoreService.archive_agent,
        (AgentCoreService.restore_agent, AgentCoreService.enable_agent),
    ),
}
each_hold = pytest.mark.parametrize(("hold", "back"), HELD.values(), ids=HELD)


async def _states(db: AsyncSession, agent: Agent) -> list[str | None]:
    return [run.state for run in (await history(db, agent)).runs]


async def _crashed(db: AsyncSession, **fields: Any) -> Agent:
    """An agent whose host died two days ago."""
    agent = await add_agent(db, **fields)
    await beat(db, agent, uuid4(), up=6 * HOUR)
    await heard_at(db, agent, utc_now() - timedelta(days=2))
    return agent


@each_hold
async def test_a_crash_stays_one_through_a_hold_and_the_next_run(
    db: AsyncSession, hold: Act, back: tuple[Act, ...]
) -> None:
    agent = await _crashed(db)
    died = agent.last_seen

    await hold(db, agent.id)
    held = (await history(db, agent)).runs
    for step in back:
        await step(db, agent.id)
    returned = await _states(db, agent)
    await beat(db, agent, uuid4())

    assert [(run.state, run.ended_at) for run in held] == [("silent", died)]
    assert returned == ["silent"]
    assert await _states(db, agent) == ["running", "silent"]


@pytest.mark.parametrize("crashed", [True, False], ids=["crashed", "running"])
async def test_a_reject_and_a_revoke_end_the_run_as_a_hold_does(
    db: AsyncSession, crashed: bool
) -> None:
    pending, active = await add_agent(db), await add_agent(db)
    for agent in (pending, active):
        await beat(db, agent, uuid4(), up=60)
        if crashed:
            await heard_at(db, agent, utc_now() - timedelta(days=2))
    pending.approval_status = AgentApprovalStatus.PENDING
    await db.flush()

    await AgentCoreService.reject_agent(db, pending.id)
    await AgentKeyCoreService.revoke_agent_key(db, active.id)

    ended = ["silent" if crashed else "unknown"]
    assert (await _states(db, pending), await _states(db, active)) == (ended, ended)


@each_hold
async def test_how_a_run_that_ended_while_held_out_ended_is_never_known(
    db: AsyncSession, hold: Act, back: tuple[Act, ...]
) -> None:
    """The server refused its heartbeats, the one that says it stops among them: the
    same is said while it is held, once it is back, and after the next run."""
    agent = await add_agent(db)
    await beat(db, agent, uuid4(), up=6 * HOUR)

    await hold(db, agent.id)
    held = await _states(db, agent)
    for step in back:
        await step(db, agent.id)
    await heard_at(db, agent, utc_now() - timedelta(hours=3))
    returned = await _states(db, agent)
    await beat(db, agent, uuid4())
    after = await history(db, agent)

    assert (held, returned) == (["unknown"], ["unknown"])
    assert [run.state for run in after.runs] == ["running", "unknown"]
    assert after.clean_stop_percent is None


@pytest.mark.parametrize("silent_first", [True, False])
@each_hold
async def test_the_same_run_heard_after_a_hold_goes_on(
    db: AsyncSession, hold: Act, back: tuple[Act, ...], silent_first: bool
) -> None:
    agent, run = await add_agent(db), uuid4()
    await beat(db, agent, run, up=6 * HOUR)
    if silent_first:
        await heard_at(db, agent, utc_now() - timedelta(hours=2))
    await hold(db, agent.id)
    for step in back:
        await step(db, agent.id)

    await beat(db, agent, run, up=6 * HOUR)
    (going,) = (await history(db, agent)).runs
    await stop(db, agent, run, up=6 * HOUR)

    assert (going.run_id, going.state, going.ended_at) == (run, "running", None)
    assert near(going.started_at, utc_now() - timedelta(hours=6))
    assert await _states(db, agent) == ["stopped"]


async def test_a_clean_stop_stays_one_through_a_hold(db: AsyncSession) -> None:
    agent, run = await add_agent(db), uuid4()
    await beat(db, agent, run)
    await stop(db, agent, run)

    await AgentCoreService.disable_agent(db, agent.id)

    assert await _states(db, agent) == ["stopped"]


async def test_an_uptime_from_a_wrong_clock_is_no_years_run(db: AsyncSession) -> None:
    """An older agent takes its uptime from its host's clock: on a host that sets its
    clock after the agent started, the first one said is a year."""
    agent, first, second, third = await add_agent(db), uuid4(), uuid4(), uuid4()
    await beat(db, agent, first, up=HOUR)
    await stop(db, agent, first, up=HOUR)
    heard = agent.last_seen
    await beat(db, agent, second, up=YEAR)
    going = await history(db, agent, limit=1)
    async with web_client_as(db, "viewer") as web:
        page = (await web.get(f"/agents/{agent.id}/runs")).text
    await beat(db, agent, third, up=5)
    after = await history(db, agent)

    assert going.runs[0].run_id == second
    assert going.runs[0].started_at == heard
    assert "Running for" in page and "Last run" not in page
    assert [run.run_id for run in after.runs] == [third, second, first]
    assert after.average_uptime_seconds is not None
    assert after.average_uptime_seconds <= HOUR


async def test_the_first_run_began_no_earlier_than_its_agent(db: AsyncSession) -> None:
    begun = utc_now() - timedelta(days=3)
    agent = await add_agent(db, created_at=begun)

    await beat(db, agent, uuid4(), up=YEAR)

    assert (await history(db, agent)).runs[0].started_at == begun


async def _older_server_heard(db: AsyncSession, agent: Agent, **row: Any) -> None:
    """What a release that keeps no runs writes of a heartbeat."""
    for name, value in {"last_seen": utc_now(), **row}.items():
        setattr(agent, name, value)
    await db.flush()


async def test_a_start_settles_what_the_older_server_heard_after_the_migration(
    db: AsyncSession,
) -> None:
    before, now_on = uuid4(), uuid4()
    restarted, stopped, held, revoked, steady, silent, unnamed, odd = [
        await add_agent(db) for _ in range(8)
    ]
    for agent in (restarted, stopped, held, revoked, steady, silent, unnamed):
        await beat(db, agent, before if agent is restarted else uuid4(), up=HOUR)
    await _older_server_heard(
        db, restarted, agent_run_id=str(now_on), uptime_seconds=60
    )
    await _older_server_heard(db, stopped, status=AgentStatus.OFFLINE)
    held.approval_status = AgentApprovalStatus.PAUSED
    revoked.api_key_hash, revoked.recovery_secret_voided_at = None, utc_now()
    await heard_at(db, silent, utc_now() - timedelta(hours=2))
    await _older_server_heard(db, unnamed, agent_run_id=None)
    await _older_server_heard(db, odd, agent_run_id="not-a-uuid")

    # The second time, as at each start after, there is nothing to settle.
    for _ in range(2):
        await AgentRunCoreService.settle_at_start(db)

        runs = {run.run_id: run for run in (await history(db, restarted)).runs}
        assert {key: run.state for key, run in runs.items()} == {
            # Whether it said that it was stopping, the older server kept no word of.
            before: "unknown",
            now_on: "running",
        }
        assert near(runs[now_on].started_at, utc_now() - timedelta(minutes=1))
        assert runs[before].ended_at == runs[now_on].started_at
        (over,) = (await history(db, stopped)).runs
        assert (over.state, over.ended_at) == ("stopped", stopped.last_seen)
        for agent, state in (
            (held, "unknown"),
            (revoked, "unknown"),
            (steady, "running"),
            (silent, "silent"),
            (unnamed, "unknown"),
        ):
            assert await _states(db, agent) == [state]
        assert await _states(db, odd) == []

    await beat(db, restarted, now_on, up=70)
    assert await _states(db, restarted) == ["running", "unknown"]


async def test_the_server_settles_the_runs_as_it_starts(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await add_agent(db)
    await _older_server_heard(db, agent, agent_run_id=str(uuid4()), uptime_seconds=60)

    class _FarEnoughError(Exception):
        """The start has settled the runs: the rest is not this test's."""

    async def _nothing(*args: Any, **kwargs: Any) -> None:
        return None

    async def _stop_here(*args: Any, **kwargs: Any) -> None:
        stored = await db.scalar(select(AgentRun).where(AgentRun.agent_id == agent.id))
        assert stored is not None
        raise _FarEnoughError

    monkeypatch.setattr(main, "init_db", _nothing)
    monkeypatch.setattr(main, "bootstrap_on_startup", _nothing)
    monkeypatch.setattr(
        main.MetricsCollectorCoreService, "rebuild_from_database", _stop_here
    )

    with pytest.raises(_FarEnoughError):
        async with main.lifespan(main.app):
            pass
