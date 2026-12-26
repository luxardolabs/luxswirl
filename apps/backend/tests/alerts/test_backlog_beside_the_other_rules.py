"""A cut-off agent's backlog beside everything else that decides a notification.

How long it is waited for, what its siblings may say meanwhile, a report that lands in
the middle of a decision, and resends, snoozes, rate limits and dependents across a cut.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Any

import pytest
from app.background.alert_decision_worker import decide_queued_alerts
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_decision_model import AgentBacklog, AlertDecisionQueue
from app.models.check_model import Check
from app.models.notification_provider_model import NotificationProvider
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import make_agent, make_alert_check_mapping, make_check
from fixtures.outbox import deliver_committed, deliver_in
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration
Run = tuple[float, bool]
ORDERS = ["live-first", "stored-first"]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


def _report(
    check: Check, who: Agent, runs: Sequence[Run], **said: Any
) -> AgentReportSubmission:
    now = utc_now()
    said = {"stored": False, "stored_left": False, "late_through": None, **said}
    return AgentReportSubmission.model_validate(
        {
            "agent_id": str(who.id),
            "timestamp": now.isoformat(),
            "checks": [
                {
                    "timestamp": (now - timedelta(minutes=ago)).isoformat(),
                    "success": ok,
                    "latency_ms": 5.0 if ok else None,
                    "error": None if ok else "timeout",
                    "check_id": str(check.id),
                    "display_name": check.display_name,
                    "check_type": "ping",
                    "target": "192.0.2.10",
                }
                for ago, ok in runs
            ],
            **said,
        }
    )


async def _store(
    db: AsyncSession, who: Agent, runs: Sequence[Run], *, check: Check, **said: Any
) -> None:
    answer = await CheckResultCoreService.process_agent_submission(
        db, _report(check, who, runs, **said), verified_key_hash=None
    )
    assert answer["results_processed"] == len(runs), answer


async def _send(
    scene: Scene,
    who: Agent,
    runs: Sequence[Run],
    *,
    check: Check | None = None,
    **said: Any,
) -> None:
    await _store(scene.db, who, runs, check=check or scene.check, **said)
    await deliver_in(scene.db)


async def _pass_time(scene: Scene, seconds: float) -> None:
    """`seconds` go by for what waits."""
    by = timedelta(seconds=seconds)
    await scene.db.execute(
        update(AgentBacklog)
        .values(
            since=AgentBacklog.since - by,
            more_until=AgentBacklog.more_until - by,
            late_until=AgentBacklog.late_until - by,
        )
        .execution_options(synchronize_session=False)
    )
    await deliver_in(scene.db)


async def _second_check(scene: Scene, who: Agent, **over: Any) -> Check:
    other = make_check(agent_id=who.id, **over)
    scene.db.add(other)
    await scene.db.flush()
    return other


# ── endless wait ──
@pytest.mark.parametrize(
    "others", [False, True], ids=["control-alone", "others-report"]
)
@pytest.mark.parametrize("ended", [False, True], ids=["down", "recovery"])
async def test_hourly_check_told_while_the_agent_reports_other_checks(
    db: AsyncSession, wire: Wire, others: bool, ended: bool
) -> None:
    """The check runs hourly and its last run was stored in a short cut. The cut is
    over, nothing more is to follow, and the agent reports its other checks every
    10 s. Ten minutes later it must have been told."""
    scene = await make_scene(db, interval_seconds=3600)
    agent = scene.agents[0]
    busy = await _second_check(scene, agent)
    await _send(scene, agent, [(60, not ended)])
    before = wire.told()
    await _send(scene, agent, [(1, ended)], stored=True)
    for n in range(60):
        await _pass_time(scene, 10)
        if others:
            await _send(scene, agent, [(0.5 - n / 1000, True)], check=busy)
    assert wire.told() == before + ["up" if ended else "down"]


# ── the clock set back after ──
@pytest.mark.parametrize("ahead", [None, -5, 30], ids=["none", "past", "future"])
async def test_a_late_through_ahead_of_the_clock_silences_nothing(
    db: AsyncSession, wire: Wire, ahead: int | None
) -> None:
    """The agent's clock ran 30 min ahead in the cut and was set right on reconnect:
    it goes on naming a moment in the future as the end of the cut."""
    scene = await make_scene(db)
    agent = scene.agents[0]
    await _send(scene, agent, [(60, True)])
    now = utc_now()
    through = None if ahead is None else (now + timedelta(minutes=ahead)).isoformat()
    for n in range(20):  # twenty minutes of the check failing each minute
        await _send(scene, agent, [(20 - n, False)], late_through=through)
        for _ in range(5):
            await _pass_time(scene, 10)
            await _store(db, agent, [], check=scene.check, late_through=through)
    assert wire.told() == ["down"]


# ── a decided outage unspoken ──
@pytest.mark.parametrize("backlog", [False, True], ids=["control", "backlog"])
async def test_a_sibling_never_ends_an_outage_that_was_told(
    db: AsyncSession, wire: Wire, backlog: bool
) -> None:
    """The stored batches did not go for a while (the live reports said no more was to
    follow), so the agent's outage was told; then they do. It is down throughout."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, a, [(60, True)])
    await _send(scene, b, [(59, True)])
    await _send(scene, a, [(10, False)])
    assert wire.told() == ["down"]
    await _send(scene, a, [(1, False)], stored_left=backlog)
    if backlog:
        await _send(scene, a, [(30, True)], stored=True, stored_left=True)
    await _send(scene, b, [(0.5, True)])
    assert wire.told() == ["down"]


# ── a report between two reads ──
@pytest.mark.parametrize("between", [False, True], ids=["control-before", "between"])
async def test_a_late_report_committed_during_a_decision(
    db: AsyncSession, wire: Wire, monkeypatch: pytest.MonkeyPatch, between: bool
) -> None:
    """The stored report commits after the decision read what waits and before it
    reads what is queued (READ COMMITTED: the second statement sees it)."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, a, [(60, True)])
    await _send(scene, b, [(59, True)])

    async def late() -> None:
        await _store(
            db,
            a,
            [(30, True), (20, False)],
            check=scene.check,
            stored=True,
            stored_left=True,
        )

    real = AlertDecisionCoreService._sort_agent_results
    done = []

    async def sort(*args: Any) -> Any:
        out = await real(*args)
        if between and not done:
            done.append(1)
            await late()
        return out

    monkeypatch.setattr(
        AlertDecisionCoreService, "_sort_agent_results", staticmethod(sort)
    )
    if not between:
        await late()
    await _send(scene, b, [(0.5, True)])
    await _send(scene, a, [(0.1, True)])
    await _pass_time(scene, 100)
    assert wire.told() == []


# ── the cut with the other rules ──
async def _reconnect(
    scene: Scene, who: Agent, order: str, stored: Sequence[Run], live: Sequence[Run]
) -> None:
    if order == "live-first":
        await _send(scene, who, live, stored_left=True)
    await _send(scene, who, stored, stored=True)
    if order == "stored-first":
        await _send(scene, who, live)
    await _pass_time(scene, 100)


@pytest.mark.parametrize("order", ORDERS)
async def test_reached_nobody_before_the_cut_and_over(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    wire.dead.add("example.test")
    await _send(scene, a, [(60, False)])
    await _reconnect(scene, a, order, [(50, True)], [(0, True)])
    wire.dead.clear()
    await deliver_in(db, now=utc_now() + timedelta(hours=1))
    assert "up" not in wire.told() or wire.told() == ["down", "up"]


@pytest.mark.parametrize("order", ORDERS)
async def test_max_resends_starts_again_for_the_new_outage(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": 5, "max_resends": 1})
    a = scene.agents[0]
    await _send(scene, a, [(60, False)])
    await scene.age_log(10)
    await _send(scene, a, [(50, False)])
    assert wire.told() == ["down", "down"]
    await _reconnect(scene, a, order, [(40, True), (30, False)], [(2, False)])
    assert wire.told() == ["down", "down", "up", "down"]
    await scene.age_log(10)
    await _send(scene, a, [(1, False)])
    assert wire.told() == ["down", "down", "up", "down", "down"]


@pytest.mark.parametrize("order", ORDERS)
async def test_snoozed_through_the_cut(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    await _send(scene, a, [(60, True)])

    async def snooze(until: Any) -> None:
        await db.execute(update(AlertCheckMapping).values(snoozed_until=until))

    await snooze(utc_now() + timedelta(hours=1))
    await _reconnect(scene, a, order, [(40, True), (30, False)], [(2, False)])
    assert wire.told() == []
    await snooze(None)
    await _send(scene, a, [(1, False)])
    assert wire.told() == ["down"]


@pytest.mark.parametrize("order", ORDERS)
async def test_rate_limited_ends_alike(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    await db.execute(
        update(NotificationProvider).values(
            rate_limit_count=2, rate_limit_window_minutes=60
        )
    )
    await _send(scene, a, [(60, False)])
    await _reconnect(scene, a, order, [(40, True), (30, False)], [(2, False)])
    assert wire.told() == ["down", "up"]
    await scene.age_log(70)
    await _send(scene, a, [(1, False)])
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("order", ORDERS)
async def test_a_dependent_behind_a_parent_down_in_the_history(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    child = await _second_check(scene, a, depends_on_check_id=scene.check.id)
    db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=child.id))
    await db.flush()
    for c in (scene.check, child):
        await _send(scene, a, [(60, True)], check=c)
    if order == "live-first":
        await _send(scene, a, [(2, True)], stored_left=True)
        await _send(scene, a, [(2, False)], check=child, stored_left=True)
    await _send(scene, a, [(30, False)], stored=True, stored_left=True)
    await _send(scene, a, [(30, False)], check=child, stored=True)
    if order == "stored-first":
        await _send(scene, a, [(2, True)])
        await _send(scene, a, [(2, False)], check=child)
    await _pass_time(scene, 100)
    assert wire.told() == ["down"]


# ── real connections, many at once ──
async def test_reports_and_workers_at_once(
    worker_db: async_sessionmaker[AsyncSession], wire: Wire
) -> None:
    rng = random.Random(7)
    async with worker_db() as db, db.begin():
        scene = await make_scene(db, agents=3, mode="replicate")
        checks = [scene.check]
        for _ in range(7):
            c = make_check(
                agent_id=scene.agents[0].id,
                assignment_mode="replicate",
                agent_selector=scene.check.agent_selector,
            )
            db.add(c)
            checks.append(c)
        await db.flush()
        for c in checks[1:]:
            db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=c.id))
    errors: list[BaseException] = []
    going = True

    async def reports(who: Agent, late: bool) -> None:
        for n in range(25):
            try:
                async with worker_db() as db, db.begin():
                    base = 100 if late else 5
                    check = rng.choice(checks)
                    await _store(
                        db,
                        who,
                        [(base - n / 10 + rng.random() / 100, True)],
                        check=check,
                        stored=late,
                        stored_left=n % 5 != 4,
                    )
            except Exception as e:
                errors.append(e)

    async def worker() -> None:
        while going:
            try:
                await decide_queued_alerts()
            except Exception as e:
                errors.append(e)
            await asyncio.sleep(0.005)

    workers = [asyncio.create_task(worker()) for _ in range(2)]
    async with asyncio.timeout(100):
        await asyncio.gather(
            *(reports(a, late) for a in scene.agents for late in (False, True, True))
        )
        async with worker_db() as db, db.begin():
            await db.execute(
                update(AgentBacklog).values(more_until=None, late_until=utc_now())
            )
        for _ in range(200):
            async with worker_db() as db:
                left = await db.scalar(
                    select(func.count()).select_from(AlertDecisionQueue)
                )
            if not left:
                break
            await asyncio.sleep(0.1)
        going = False
        await asyncio.gather(*workers)
    assert errors == []
    assert left == 0


# ── the same race, for real ──
@pytest.mark.parametrize("between", [False, True], ids=["control-before", "between"])
async def test_a_late_report_on_another_connection_during_a_decision(
    worker_db: async_sessionmaker[AsyncSession],
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    between: bool,
) -> None:
    async with worker_db() as db, db.begin():
        scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents

    async def send(who: Agent, runs: Sequence[Run], **said: Any) -> None:
        async with worker_db() as db, db.begin():
            await _store(db, who, runs, check=scene.check, **said)

    async def late() -> None:
        await send(a, [(30, True), (20, False)], stored=True, stored_left=True)

    await send(a, [(60, True)])
    await send(b, [(59, True)])
    await deliver_committed()
    real = AlertDecisionCoreService._sort_agent_results
    done = []

    async def sort(*args: Any) -> Any:
        out = await real(*args)
        if between and not done:
            done.append(1)
            await late()
        return out

    monkeypatch.setattr(
        AlertDecisionCoreService, "_sort_agent_results", staticmethod(sort)
    )
    if not between:
        await late()
    await send(b, [(0.5, True)])
    await deliver_committed()
    await send(a, [(0.1, True)])
    await deliver_committed()
    assert wire.told() == []


# ── the rows a backlog leaves ──
async def test_each_stored_report_leaves_a_row_a_check(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    for n in range(30):
        await _send(scene, a, [(90 - n, True)], stored=True, stored_left=True)
    rows = await db.scalar(select(func.count()).select_from(AlertDecisionQueue))
    assert rows <= 2, rows


# ── moved, or switched ──
async def test_moved_while_its_results_wait(db: AsyncSession, wire: Wire) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    b = make_agent()
    db.add(b)
    await db.flush()
    await _send(scene, a, [(60, False)])
    await _send(scene, a, [(2, False)], stored_left=True)
    await _send(scene, a, [(40, True), (30, False)], stored=True, stored_left=True)
    scene.check.agent_id = b.id
    await db.flush()
    await _send(scene, b, [(0.5, True)])
    await _pass_time(scene, 100)
    assert wire.told() == ["down", "up"]


async def test_paused_mid_backlog_leaves_nothing_queued(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    await _send(scene, a, [(60, True)])
    await _send(scene, a, [(2, False)], stored_left=True)
    await _send(scene, a, [(40, True)], stored=True, stored_left=True)
    a.approval_status = "paused"
    await db.flush()
    await _pass_time(scene, 100)
    assert await db.scalar(select(func.count()).select_from(AlertDecisionQueue)) == 0


async def test_a_long_backlog_does_not_silence_an_outage_going_on(
    db: AsyncSession, wire: Wire
) -> None:
    """A day's backlog can take longer than anyone should wait: past fifteen minutes
    what goes on now is told, while the rest still comes."""
    scene = await make_scene(db)
    agent = scene.agents[0]
    await _send(scene, agent, [(600, True)])
    for n in range(20):
        await _send(scene, agent, [(500 - n, True)], stored=True, stored_left=True)
        await _send(scene, agent, [(1 - n / 100, False)], stored_left=True)
        assert wire.told() == ([] if n <= 14 else ["down"]), n
        await _pass_time(scene, 60)


async def test_an_agent_cut_off_again_later_is_waited_for_again(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    agent = scene.agents[0]
    await _send(scene, agent, [(600, True)], stored_left=True)
    await _pass_time(scene, 3600)
    await _send(scene, agent, [(2, False)], stored_left=True)
    assert wire.told() == []
    await _send(scene, agent, [(4, True), (3, False)], stored=True)
    assert wire.told() == ["down"]
