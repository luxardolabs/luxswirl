"""An outage that was over when a cut-off agent reported it sends nothing.

The agent sends its live results and those it stored by two loops, so either can
arrive first. Judged by the order they came in, the same outage was told late with its
recovery, or not at all. Each case here is run in both orders and must end the same;
what goes on is always told, and what was told before the cut gets its end.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_decision_model import AlertDecisionQueue
from app.models.check_result_model import CheckResult
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.outbox import deliver_in
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MODES = ["manual", "distribute", "replicate"]
ORDERS = ["live-first", "stored-first"]
# A run: how many minutes ago, and whether it passed (a number: passed, that slow).
Run = tuple[float, bool | float]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _send(
    scene: Scene, who: Agent, runs: Sequence[Run], *, late: bool = False, **said: Any
) -> None:
    """One report of these runs as the agent sends it, decided and delivered."""
    now = utc_now()
    said = {"late_through": now.isoformat() if late else None, **said}
    answer = await CheckResultCoreService.process_agent_submission(
        scene.db,
        AgentReportSubmission.model_validate(
            {
                "agent_id": str(who.id),
                "timestamp": now.isoformat(),
                "checks": [
                    {
                        "timestamp": (now - timedelta(minutes=ago)).isoformat(),
                        "success": ok is not False,
                        "latency_ms": None if ok is False else float(ok) * 5,
                        "error": "timeout" if ok is False else None,
                        "check_id": str(scene.check.id),
                        "display_name": scene.check.display_name,
                        "check_type": "ping",
                        "target": "192.0.2.10",
                    }
                    for ago, ok in runs
                ],
                **{key: value for key, value in said.items() if value != "unsaid"},
            }
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    await deliver_in(scene.db)


async def _reconnect(
    scene: Scene, who: Agent, order: str, stored: Sequence[Run], live: Sequence[Run]
) -> None:
    sends = [(live, False), (stored, True)]
    for runs, late in sends if order == "live-first" else reversed(sends):
        await _send(scene, who, runs, late=late)


async def _wait_out(scene: Scene) -> None:
    """The waiting late results come due."""
    await scene.db.execute(
        update(AlertDecisionQueue)
        .where(AlertDecisionQueue.due_at.is_not(None))
        .values(due_at=utc_now() - timedelta(seconds=1))
    )
    await deliver_in(scene.db)


async def _queued(scene: Scene) -> int:
    return (
        await scene.db.scalar(select(func.count()).select_from(AlertDecisionQueue)) or 0
    )


async def _scene(db: AsyncSession, mode: str, **over: Any) -> tuple[Scene, Agent]:
    """A scene of `mode`, and the agent that is cut off."""
    scene = await make_scene(db, agents=1 if mode == "manual" else 2, mode=mode, **over)
    agent = scene.owner_and_other()[0] if mode == "distribute" else scene.agents[0]
    return scene, agent


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("mode", MODES)
async def test_an_outage_over_when_it_arrived_sends_nothing(
    db: AsyncSession, wire: Wire, mode: str, order: str
) -> None:
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(60, True)])
    stored = [(50, True), (40, False), (39, False), (30, True), (20, True)]
    await _reconnect(scene, agent, order, stored, [(0, True)])
    await _wait_out(scene)

    assert wire.told() == []
    assert await _queued(scene) == 0
    kept = select(func.count()).where(CheckResult.success.is_(False))
    assert await db.scalar(kept) == 2  # it shows in the history


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("mode", MODES)
async def test_one_whose_end_is_the_first_live_result_sends_nothing(
    db: AsyncSession, wire: Wire, mode: str, order: str
) -> None:
    """Nothing in the stored report says that it ended."""
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(60, True)])
    await _reconnect(scene, agent, order, [(3, False), (2, False)], [(0, True)])
    await _wait_out(scene)

    assert wire.told() == []
    assert await _queued(scene) == 0


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("mode", MODES)
async def test_an_outage_still_going_on_is_told_once_with_its_end(
    db: AsyncSession, wire: Wire, mode: str, order: str
) -> None:
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(60, True)])
    stored = [(50, False), (40, True), (30, False), (20, False)]
    await _reconnect(scene, agent, order, stored, [(1, False)])
    await _wait_out(scene)
    assert wire.told() == ["down"]

    await _send(scene, agent, [(0, True)])
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("mode", MODES)
async def test_an_outage_told_before_the_cut_gets_its_end(
    db: AsyncSession, wire: Wire, mode: str, order: str
) -> None:
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(60, False)])
    assert wire.told() == ["down"]
    stored = [(50, False), (40, True), (30, False), (20, True)]
    await _reconnect(scene, agent, order, stored, [(0, True)])
    await _wait_out(scene)

    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("order", ORDERS)
async def test_a_recovery_undone_before_it_arrived_is_not_told(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    """It is down as it was told: the end that a newer failure undid says nothing."""
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(60, False)])
    await _reconnect(scene, agent, order, [(50, True), (40, False)], [(1, False)])
    await _wait_out(scene)
    assert wire.told() == ["down"]

    await _send(scene, agent, [(0, True)])
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("mode", MODES)
async def test_a_late_result_nothing_newer_follows_is_decided_when_due(
    db: AsyncSession, wire: Wire, mode: str
) -> None:
    """The check runs once an hour: as far as anyone knows, it is down."""
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(130, True)])
    await _send(scene, agent, [(70, True), (10, False)], late=True)
    assert wire.told() == []
    assert await _queued(scene) == 1

    await _wait_out(scene)
    assert wire.told() == ["down"]
    assert await _queued(scene) == 0
    await _send(scene, agent, [(0, True)])
    assert wire.told() == ["down", "up"]


async def test_a_late_recovery_nothing_newer_follows_is_told_when_due(
    db: AsyncSession, wire: Wire
) -> None:
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(60, False)])
    await _send(scene, agent, [(10, True)], late=True)
    assert wire.told() == ["down"]
    await _wait_out(scene)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("live_after", range(5))
async def test_a_backlog_in_several_reports_ends_the_same(
    db: AsyncSession, wire: Wire, live_after: int
) -> None:
    """The live report comes in among them, wherever it does."""
    scene, agent = await _scene(db, "replicate")
    await _send(scene, agent, [(60, True)])
    backlog: list[Sequence[Run]] = [
        [(50, True), (45, False)],
        [(44, False), (43, True)],
        [(42, False)],
        [(41, False), (30, True)],
    ]
    for n, runs in enumerate([*backlog, []]):
        if n == live_after:
            await _send(scene, agent, [(0, True)])
        if runs:
            await _send(scene, agent, runs, late=True)
    await _wait_out(scene)

    assert wire.told() == []
    assert await _queued(scene) == 0


@pytest.mark.parametrize("mode", MODES)
async def test_a_short_outage_reported_in_time_is_told_with_its_end(
    db: AsyncSession, wire: Wire, mode: str
) -> None:
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(2, True)])
    await _send(scene, agent, [(0.4, False), (0.2, True)])

    assert wire.told() == ["down", "up"]


SLOW = {
    "trigger_type": "threshold",
    "trigger_config": {"metric": "latency_ms", "operator": ">", "value": 1000},
}


@pytest.mark.parametrize("alert", [{}, SLOW], ids=["status", "latency"])
async def test_a_sibling_never_tells_of_a_cut_off_agents_history(
    db: AsyncSession, wire: Wire, alert: dict[str, Any]
) -> None:
    """The other agent reports on while the first one's late results wait: they are
    judged with it as it was before the cut."""
    scene, agent = await _scene(db, "replicate", alert=alert)
    other = scene.agents[1]
    bad: bool | float = 1000.0 if alert else False
    await _send(scene, agent, [(60, True)])
    await _send(scene, other, [(59, True)])
    for ago in (3, 2):
        await _send(scene, agent, [(ago + 0.5, True), (ago, bad)], late=True)
        await _send(scene, other, [(ago - 0.5, True)])
    assert wire.told() == []

    await _send(scene, other, [(0.3, True)])
    await _send(scene, agent, [(0.2, True)])
    await _send(scene, other, [(0.1, True)])
    await _wait_out(scene)
    assert wire.told() == []
    assert await _queued(scene) == 0


async def test_a_latency_breach_over_when_it_arrived_sends_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    """The live run timed out, so it says nothing of the latency."""
    scene, agent = await _scene(db, "manual", alert=SLOW)
    await _send(scene, agent, [(60, True)])
    await _send(scene, agent, [(50, 1000.0), (40, True)], late=True)
    await _send(scene, agent, [(1, False)])
    await _send(scene, agent, [(0, True)])
    assert wire.told() == []


async def test_a_returning_owners_history_is_no_word_of_a_moved_check(
    db: AsyncSession, wire: Wire
) -> None:
    """Another agent of the pool took the check over and finds it up; the first one
    comes back to its checks with what it saw before it was cut off."""
    scene = await make_scene(db, agents=2, mode="distribute")
    owner, stand_in = scene.owner_and_other()
    await _send(scene, owner, [(60, True)])
    owner.last_seen = utc_now() - timedelta(hours=1)
    await db.flush()
    await _send(scene, stand_in, [(10, True)])
    await _send(scene, owner, [(50, False), (40, False)], late=True)
    await _wait_out(scene)
    assert wire.told() == []

    owner.last_seen = utc_now()
    await db.flush()
    await _send(scene, owner, [(0, True)])
    assert wire.told() == []


async def test_failures_while_cut_off_count_towards_the_alerts_number(
    db: AsyncSession, wire: Wire
) -> None:
    scene, agent = await _scene(
        db, "manual", alert={"trigger_config": {"consecutive_failures": 3}}
    )
    await _send(scene, agent, [(60, True)])
    await _reconnect(
        scene, agent, "stored-first", [(3, False), (2, False)], [(1, False)]
    )
    assert wire.told() == ["down"]


@pytest.mark.parametrize("ago", [60, 3], ids=["old", "fresh"])
async def test_an_agent_that_does_not_say_is_judged_by_the_age(
    db: AsyncSession, wire: Wire, ago: float
) -> None:
    """An earlier release: a result it held for over ten minutes is a late one."""
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(90, True)], late_through="unsaid")
    await _send(scene, agent, [(ago, False), (ago - 1, True)], late_through="unsaid")
    await _wait_out(scene)
    assert wire.told() == ([] if ago == 60 else ["down", "up"])


async def test_an_agent_that_says_none_is_late_is_believed(
    db: AsyncSession, wire: Wire
) -> None:
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(60, False), (59, True)])
    assert wire.told() == ["down", "up"]


async def test_the_migration_goes_down_and_up(db: AsyncSession) -> None:
    path = Path(__file__).parents[2] / "alembic" / "versions" / "035_late_results.py"
    spec = importlib.util.spec_from_file_location("late_results", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scene, agent = await _scene(db, "manual")
    at: datetime = utc_now()
    await scene.store(agent, at, False)

    def step(name: str) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            getattr(module, name)()

    async def columns() -> int:
        return (
            await db.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns WHERE table_name"
                    " = 'alert_decision_queue' AND column_name IN ('late_from', 'due_at')"
                )
            )
            or 0
        )

    connection = (await db.connection()).sync_connection
    await db.run_sync(lambda _: step("downgrade"))
    assert await columns() == 0
    await db.run_sync(lambda _: step("upgrade"))
    assert await columns() == 2
    row = (await db.execute(select(AlertDecisionQueue))).scalar_one()
    assert (row.result_timestamp, row.due_at, row.late_from) == (at, None, None)
