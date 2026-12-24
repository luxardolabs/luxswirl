"""A no-data alert reads an agent's result times by the server's clock: an
agent whose clock is slow reports on time and is not silent. A right clock and
a fast one are read as they are stamped, as before."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.clock_lead import next_clock_lag
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.outbox import deliver_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _watched(db: AsyncSession) -> Scene:
    scene = await make_scene(
        db, alert={"trigger_type": "no_data", "trigger_config": {"missed_intervals": 3}}
    )
    scene.check.created_at = utc_now() - timedelta(days=1)
    await db.flush()
    return scene


async def _report(scene: Scene, ago: int, clock: int) -> None:
    """A result run and sent `ago` seconds ago, by a clock `clock` seconds
    ahead of the server's (behind it when negative)."""
    (agent,) = scene.agents
    at = utc_now() - timedelta(seconds=ago) + timedelta(seconds=clock)
    # The report arrives now, whatever age the result has.
    await scene.store(agent, at, True, sent_at=utc_now() + timedelta(seconds=clock))
    await scene.db.refresh(agent)


async def _pass(scene: Scene) -> None:
    scene.agents[0].last_seen = utc_now()
    await scene.db.flush()
    await SilenceAlertCoreService.evaluate(scene.db)
    await deliver_in(scene.db)


@pytest.mark.parametrize("clock", [0, -300, -7200, 200], ids=str)
async def test_an_agent_reporting_on_time_is_not_silent(
    db: AsyncSession, wire: Wire, clock: int
) -> None:
    scene = await _watched(db)
    for ago in (120, 60, 5):
        await _report(scene, ago, clock)
    await _pass(scene)
    await scene.age_log(6)
    await _pass(scene)

    assert [context.error_message for _, context in wire.got] == []


@pytest.mark.parametrize("clock", [0, -300], ids=str)
async def test_an_agent_that_stops_reporting_is_silent_once_and_recovers(
    db: AsyncSession, wire: Wire, clock: int
) -> None:
    scene = await _watched(db)
    await _report(scene, 600, clock)
    await _pass(scene)
    await _pass(scene)
    assert wire.told() == ["down"]
    message = wire.got[0][1].error_message
    assert message is not None and "10 min" in message

    await scene.age_log(1)
    await _report(scene, 1, clock)
    await _pass(scene)
    assert wire.told() == ["down", "up"]


async def test_a_fast_clock_is_read_as_it_is_stamped(
    db: AsyncSession, wire: Wire
) -> None:
    """200 s fast, silent 300 s: stamped 100 s ago, within the 240 s."""
    scene = await _watched(db)
    await _report(scene, 300, 200)
    await _pass(scene)
    assert wire.told() == []


async def test_a_clock_set_back_two_hours_raises_no_false_silence(
    db: AsyncSession, wire: Wire
) -> None:
    """Results stamped before the clock went back stay the newest by stamp for
    two hours: those stamped since show the check reporting."""
    scene = await _watched(db)
    await _report(scene, 600, 0)
    await _report(scene, 5, -7200)
    await _pass(scene)

    assert wire.told() == []


@pytest.mark.parametrize(
    "line", [0, 15, 30, 45, 60, 90], ids=lambda seconds: f"{seconds}s"
)
def test_a_clock_steady_to_a_few_seconds_is_written_once_at_most(line: int) -> None:
    """Wherever it sits, on a line of the lag's included."""
    kept: int | None = None
    writes = 0
    for n in range(40):
        lag = next_clock_lag(kept, line + (n % 2) * 5)
        writes += lag != kept
        kept = lag
    assert writes <= 1


def test_a_lag_goes_once_the_clock_is_well_inside_the_margin() -> None:
    assert next_clock_lag(None, 30) is None
    assert next_clock_lag(None, 31) == 31
    assert next_clock_lag(31, 16) == 31
    assert next_clock_lag(31, 15) is None
    # Far from the lag kept: read anew, and 20 s behind is a right clock.
    assert next_clock_lag(300, 20) is None


async def _lag(db: AsyncSession, agent: Agent) -> int | None:
    lag: int | None = await db.scalar(
        select(Agent.clock_behind_seconds).where(Agent.id == agent.id)
    )
    return lag


async def test_the_lag_is_stored_and_goes_with_the_clock_set_right(
    db: AsyncSession,
) -> None:
    scene = await _watched(db)
    (agent,) = scene.agents
    await _report(scene, 5, -300)
    lag = await _lag(db, agent)
    assert lag is not None and 299 <= lag <= 305
    assert agent.clock_ahead_seconds is None

    await _report(scene, 1, -305)
    assert await _lag(db, agent) == lag
    await _report(scene, 1, -600)
    drifted = await _lag(db, agent)
    assert drifted is not None and drifted >= 599
    await _report(scene, 1, 0)
    assert await _lag(db, agent) is None
