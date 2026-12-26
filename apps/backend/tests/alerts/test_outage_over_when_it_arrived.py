"""An outage that was over when a cut-off agent reported it sends nothing.

The agent sends its live results and those it stored by two loops, so either can
arrive first. Judged by the order they came in, the same outage was told late with its
recovery, or not at all. Each case here is run in both orders and must end the same;
what goes on is always told, and what was told before the cut gets its end.
"""

from __future__ import annotations

import importlib.util
import random
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_decision_model import AgentBacklog, AlertDecisionQueue
from app.models.alert_hold_model import AlertHold
from app.models.check_result_model import CheckResult
from app.models.notification_log_model import NotificationLog
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.outbox import deliver_in
from sqlalchemy import delete, func, select, text, update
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
    scene: Scene,
    who: Agent,
    runs: Sequence[Run],
    *,
    late: bool = False,
    left: bool = False,
    says: bool = True,
    days: int | None = None,
    **said: Any,
) -> None:
    """One report of these runs as the agent sends it, decided and delivered: read
    back from its disk (`late`), more to follow (`left`); or as an agent sends it that
    does not say (`says`)."""
    now = utc_now()
    metrics = {}
    if days is not None:
        expires = (now + timedelta(days=days, hours=1)).strftime(
            "%b %d %H:%M:%S %Y GMT"
        )
        metrics = {"response": {"ssl_certificate": {"expiration_date": expires}}}
    if says:
        said = {"stored": late, "stored_left": left, "late_through": None, **said}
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
                        "metrics": metrics,
                    }
                    for ago, ok in runs
                ],
                **said,
            }
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    await deliver_in(scene.db)


async def _reconnect(
    scene: Scene, who: Agent, order: str, stored: Sequence[Run], live: Sequence[Run]
) -> None:
    if order == "live-first":
        await _send(scene, who, live, left=True)
    await _send(scene, who, stored, late=True)
    if order == "stored-first":
        await _send(scene, who, live)


async def _wait_out(scene: Scene) -> None:
    """The waiting results come due: the agent says no more."""
    past = utc_now() - timedelta(seconds=1)
    await scene.db.execute(update(AgentBacklog).values(late_until=past))
    await scene.db.execute(
        update(AgentBacklog)
        .where(AgentBacklog.more_until.is_not(None))
        .values(more_until=past)
    )
    await deliver_in(scene.db)


async def _nearly_due(scene: Scene) -> None:
    """Seconds before the waiting results come due."""
    soon = utc_now() + timedelta(seconds=5)
    await scene.db.execute(update(AgentBacklog).values(late_until=soon))
    await scene.db.execute(
        update(AgentBacklog)
        .where(AgentBacklog.more_until.is_not(None))
        .values(more_until=soon)
    )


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
@pytest.mark.parametrize("mode", MODES)
async def test_one_told_before_the_cut_ended_and_another_goes_on(
    db: AsyncSession, wire: Wire, mode: str, order: str
) -> None:
    """The first gets its end, and the one going on is told as a new one."""
    scene, agent = await _scene(db, mode)
    await _send(scene, agent, [(60, False)])
    stored = [(55, False), (50, True), (45, False), (43, True), (40, False)]
    await _reconnect(scene, agent, order, stored, [(1, False)])
    await _wait_out(scene)
    assert wire.told() == ["down", "up", "down"]

    await _send(scene, agent, [(0, True)])
    assert wire.told() == ["down", "up", "down", "up"]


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
@pytest.mark.parametrize("waits_out", [False, True], ids=["quick", "slow"])
async def test_a_backlog_in_several_reports_ends_the_same(
    db: AsyncSession, wire: Wire, live_after: int, waits_out: bool
) -> None:
    """The live report comes in among them, wherever it does; each report puts off
    when the results are due, so a backlog that takes long is waited for."""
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
            await _send(scene, agent, [(0, True)], left=n < len(backlog))
        if runs:
            if waits_out:
                await _nearly_due(scene)
            await _send(scene, agent, runs, late=True, left=n < len(backlog) - 1)
    await _wait_out(scene)

    assert wire.told() == []
    assert await _queued(scene) == 0


async def test_an_agent_that_goes_mid_backlog_is_judged_by_what_it_sent(
    db: AsyncSession, wire: Wire
) -> None:
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(60, True)])
    await _send(scene, agent, [(1, False)], left=True)
    await _send(scene, agent, [(50, True), (45, False)], late=True, left=True)
    assert wire.told() == []
    await _wait_out(scene)
    assert wire.told() == ["down"]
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


THREE = {"trigger_config": {"consecutive_failures": 3}}


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("trigger", ["status_change", "repeated_failure"])
async def test_failures_while_cut_off_count_towards_the_alerts_number(
    db: AsyncSession, wire: Wire, mode: str, order: str, trigger: str
) -> None:
    scene, agent = await _scene(db, mode, alert={"trigger_type": trigger, **THREE})
    await _send(scene, agent, [(60, True)])
    await _reconnect(scene, agent, order, [(3, False), (2, False)], [(1, False)])
    await _wait_out(scene)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("order", ORDERS)
async def test_passes_while_cut_off_break_the_alerts_number(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    """Two failures before the cut, passes during it, one after: one in a row."""
    scene, agent = await _scene(db, "manual", alert=THREE)
    await _send(scene, agent, [(62, True), (61, False), (60, False)])
    await _reconnect(scene, agent, order, [(50, True), (40, True)], [(1, False)])
    await _wait_out(scene)
    assert wire.told() == []


@pytest.mark.parametrize("order", ORDERS)
async def test_a_hold_ends_with_its_outage_while_cut_off(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    """Held for an outage older than the alert; it ended, and another goes on."""
    scene, agent = await _scene(db, "manual", alert={"is_global": True})
    await _send(scene, agent, [(45, False)])
    wire.got.clear()
    held_since = (await db.execute(select(CheckResult.timestamp))).scalar_one()
    await db.execute(delete(NotificationLog))
    db.add(
        AlertHold(
            alert_id=scene.alert.id, check_id=scene.check.id, held_since=held_since
        )
    )
    await db.flush()
    await _reconnect(scene, agent, order, [(30, True), (20, False)], [(2, False)])
    await _wait_out(scene)
    await _send(scene, agent, [(1, False)])
    assert wire.told() == ["down"]


@pytest.mark.parametrize("order", ORDERS)
async def test_stored_results_stamped_by_a_clock_that_ran_ahead(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    """It was set right once the link was back: they are late all the same."""
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(60, True)])
    await _reconnect(scene, agent, order, [(-1, False), (-2, True)], [(0, True)])
    await _wait_out(scene)
    assert wire.told() == []


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("goes_on", [False, True])
async def test_certificates(
    db: AsyncSession, wire: Wire, order: str, goes_on: bool
) -> None:
    alert = {
        "trigger_type": "ssl_cert_expiry",
        "trigger_config": {"days_thresholds": [30]},
    }
    scene, agent = await _scene(db, "manual", alert=alert)
    await _send(scene, agent, [(60, True)], days=90)
    sends = [([(1.0, True)], False, 5 if goes_on else 90), ([(30.0, True)], True, 20)]
    for runs, late, days in sends if order == "live-first" else reversed(sends):
        await _send(
            scene,
            agent,
            runs,
            late=late,
            left=order == "live-first" and not late,
            days=days,
        )
    await _wait_out(scene)
    assert wire.told() == (["down"] if goes_on else [])


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("trigger", ["status", "latency"])
@pytest.mark.parametrize("mode", MODES)
async def test_a_cut_split_and_mixed_at_random_ends_as_it_stands(
    db: AsyncSession, wire: Wire, mode: str, trigger: str, seed: int
) -> None:
    rng = random.Random(f"{mode}{trigger}{seed}")
    bad: bool | float = False if trigger == "status" else 1000.0
    scene, agent = await _scene(db, mode, alert=SLOW if trigger == "latency" else None)
    other = scene.agents[1] if mode == "replicate" else None
    before, after = rng.random() < 0.5, rng.random() < 0.5
    sibling = other is None or rng.random() < 0.7
    await _send(scene, agent, [(100, before or bad)])
    if other:
        await _send(scene, other, [(99, sibling or bad)])
    minutes = sorted(rng.sample(range(5, 90), rng.randint(2, 12)), reverse=True)
    runs: list[Run] = [(float(m), rng.random() < 0.5 or bad) for m in minutes]
    was_up = any(ok is True for _, ok in runs)
    parts: list[Sequence[Run]] = []
    while runs:
        n = rng.randint(1, len(runs))
        parts.append(runs[:n])
        runs = runs[n:]
    live_at = rng.randint(0, len(parts))
    beside = [4.5, 2.5, 0.8] if other else []
    for n in range(len(parts) + 1):
        if n == live_at:
            await _send(scene, agent, [(1.0, after or bad)], left=n < len(parts))
        if beside and other and rng.random() < 0.6:
            await _send(scene, other, [(beside.pop(0), sibling or bad)])
        if n < len(parts):
            await _send(scene, agent, parts[n], late=True, left=n < len(parts) - 1)
    await _wait_out(scene)

    expected = [] if before and sibling else ["down"]
    if sibling and not before:
        # What was told before the cut ended in it, or by the live result.
        expected += ["up"] if after else ["up", "down"] if was_up else []
    elif sibling and not after:
        expected += ["down"]
    assert wire.told() == expected
    assert await _queued(scene) == 0


@pytest.mark.parametrize("ago", [60, 3], ids=["old", "fresh"])
async def test_an_agent_that_does_not_say_is_judged_by_the_age(
    db: AsyncSession, wire: Wire, ago: float
) -> None:
    """An earlier release: a result it held for over ten minutes is a late one."""
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(90, True)], says=False)
    await _send(scene, agent, [(ago, False), (ago - 1, True)], says=False)
    await _wait_out(scene)
    assert wire.told() == ([] if ago == 60 else ["down", "up"])


@pytest.mark.parametrize(
    "said",
    [
        {"timestamp": "0001-01-01T00:05:00Z"},
        {"late_through": "0001-01-01T00:00:00+14:00", "stored_left": False},
        {"late_through": "9999-12-31T23:59:59-14:00", "stored_left": True},
    ],
)
async def test_a_stamp_no_clock_should_hold_costs_no_report(
    db: AsyncSession, wire: Wire, said: dict[str, Any]
) -> None:
    scene, agent = await _scene(db, "manual")
    await _send(scene, agent, [(1, True)], says=False, **said)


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
                    " = 'alert_decision_queue' AND column_name IN ('late_from', 'agent_id')"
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
    assert (row.result_timestamp, row.agent_id, row.late_from) == (at, None, None)
