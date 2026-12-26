"""A check several agents run is judged by each agent's own results, in each
agent's own order: one agent's later stamp never hides another's outage, and
an agent that does not run the check never decides it."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.crud.alert_decision_crud import AlertDecisionCRUD
from app.models.check_result_model import CheckResult
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from fixtures.alert_scene import Wire, make_scene, open_wire
from fixtures.outbox import decide_in
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.mark.parametrize("arrives_late", [False, True], ids=["control", "late"])
async def test_an_agents_outage_reported_after_a_siblings_success_is_told(
    db: AsyncSession, wire: Wire, arrives_late: bool
) -> None:
    """A result is stamped when its run started: B's failing run waits out its
    timeout and is reported after A's run, which started later and succeeded."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    start = utc_now() - timedelta(minutes=15)
    for n in range(4):
        minute = start + timedelta(minutes=n)
        runs = [(b, minute, False), (a, minute + timedelta(seconds=10), True)]
        for who, at, ok in reversed(runs) if arrives_late else runs:
            await scene.report(who, at, ok)

    stored = await db.scalar(
        select(func.count())
        .select_from(CheckResult)
        .where(CheckResult.agent_id == b.id, CheckResult.success.is_(False))
    )
    assert stored == 4
    assert wire.told() == ["down"]


@pytest.mark.parametrize("fast", [0, 90], ids=["control", "fast-sibling"])
async def test_a_siblings_fast_clock_hides_no_outage(
    db: AsyncSession, wire: Wire, fast: int
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    start = utc_now() - timedelta(minutes=15)
    for n in range(6):
        at = start + timedelta(minutes=n)
        await scene.report(b, at, n < 2)
        await scene.report(a, at + timedelta(seconds=10 + fast), True)

    assert wire.told() == ["down"]


@pytest.mark.parametrize("late", [False, True], ids=["control", "late"])
async def test_an_agents_recovery_reported_after_a_siblings_success_is_told(
    db: AsyncSession, wire: Wire, late: bool
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    start = utc_now() - timedelta(minutes=15)
    await scene.report(b, start, False)
    for n in range(1, 4):
        at = start + timedelta(minutes=n)
        runs = [(b, at, True), (a, at + timedelta(seconds=10), True)]
        for who, when, ok in reversed(runs) if late else runs:
            await scene.report(who, when, ok)

    assert wire.told() == ["down", "up"]


async def test_a_late_success_recovers_nothing_a_sibling_holds_down(
    db: AsyncSession, wire: Wire
) -> None:
    """B's recovery is decided after A's newer failure: A holds the check down
    whatever B's stamp, and one outage is told, then its one end."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    start = utc_now() - timedelta(minutes=15)
    await scene.report(a, start, True)
    await scene.report(b, start + timedelta(seconds=1), False)
    await scene.report(a, start + timedelta(seconds=70), False)
    await scene.report(b, start + timedelta(seconds=60), True)
    assert wire.told() == ["down"]

    await scene.report(a, start + timedelta(seconds=130), True)
    assert wire.told() == ["down", "up"]


async def test_reports_sent_again_repeat_and_set_back_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    start = utc_now() - timedelta(minutes=15)
    runs = [
        (who, start + timedelta(minutes=n, seconds=s), n > 1)
        for n in range(4)
        for who, s in ((a, 0), (b, 10))
    ]
    for run in runs:
        await scene.report(*run)
    for run in [*runs, *reversed(runs)]:
        await scene.report(*run)

    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("batch", [1, 3], ids=["one-at-a-time", "in-batches"])
async def test_results_waiting_to_be_decided_are_told_in_order(
    db: AsyncSession, wire: Wire, batch: int
) -> None:
    """B's outage and its end were reported in time, and wait for the worker while A
    runs on: both are told, in B's order, and the check is left up. (Results B could
    not send in time are `test_outage_over_when_it_arrived`'s.)"""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    start = utc_now() - timedelta(minutes=15)
    for n in range(8):
        await scene.report(a, start + timedelta(minutes=n, seconds=30), True)
    for n in range(6):
        await scene.store(b, start + timedelta(minutes=n), n not in (2, 3))
    while await AlertDecisionCoreService.decide_check(db, scene.check.id, batch):
        pass
    await scene.report(a, start + timedelta(minutes=9), True)

    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("posts", [False, True], ids=["control", "pool-agent-posts"])
async def test_a_pool_agent_silences_no_check_it_does_not_run(
    db: AsyncSession, wire: Wire, posts: bool
) -> None:
    """A distribute check runs on its owner alone. Another agent of its pool
    posts a success stamped just inside the clock tolerance before each of the
    owner's failing reports: its results are stored and decide nothing."""
    scene = await make_scene(db, agents=2, mode="distribute")
    owner, other = scene.owner_and_other()
    for _ in range(4):
        if posts:
            await scene.report(other, utc_now() + timedelta(seconds=290), True)
        await scene.report(owner, utc_now(), False)

    assert wire.told() == ["down"]


async def test_a_pool_agents_undecided_results_hold_back_no_owners(
    db: AsyncSession, wire: Wire
) -> None:
    """The same stamp dropped undecided, no alert on the check at the time."""
    scene = await make_scene(db, agents=2, mode="distribute")
    owner, other = scene.owner_and_other()
    await scene.store(other, utc_now() + timedelta(seconds=290), True)
    scene.alert.is_enabled = False
    await db.flush()
    await decide_in(db)
    assert await AlertDecisionCRUD.queued_for_check(db, scene.check.id, 10) == []
    scene.alert.is_enabled = True
    await db.flush()
    await scene.report(owner, utc_now(), False)

    assert wire.told() == ["down"]


async def test_a_returning_owners_backlog_sets_nothing_back(
    db: AsyncSession, wire: Wire
) -> None:
    """The owner was cut off and failed; its stand-in found the check up. The
    owner's buffered failures arrive once it runs the check again."""
    scene = await make_scene(db, agents=2, mode="distribute")
    owner, stand_in = scene.owner_and_other()
    start = utc_now() - timedelta(minutes=15)
    await scene.report(owner, start, True)
    owner.last_seen = utc_now() - timedelta(hours=2)
    await db.flush()
    for n in range(5, 9):
        await scene.report(stand_in, start + timedelta(minutes=n), True)
    owner.last_seen = utc_now()
    await db.flush()
    for n in range(1, 8):
        await scene.report(owner, start + timedelta(minutes=n), False)

    assert wire.told() == []


async def test_a_result_stored_while_a_check_is_decided_stays_queued(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sibling's older result is stored between the read of the queue and its
    removal: only the results taken leave the queue."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    at = utc_now() - timedelta(minutes=5)
    await scene.store(a, at, True)
    read = AlertDecisionCRUD.queued_for_check

    async def then_another(*args: object, **kwargs: object) -> object:
        queued = await read(db, scene.check.id, 10)
        await scene.store(b, at - timedelta(seconds=10), False)
        return queued

    monkeypatch.setattr(
        AlertDecisionCRUD, "queued_for_check", staticmethod(then_another)
    )
    await AlertDecisionCoreService.decide_check(db, scene.check.id, 10)

    assert await read(db, scene.check.id, 10) == [at - timedelta(seconds=10)]
