"""A check several agents run, with one of them or two cut off at once.

Whether an outage told before the cut ended in it is read from every agent's results: the
first moment they had all last passed. What goes on may be the sibling's. And a link that
keeps dropping is waited for each time.
"""

from __future__ import annotations

import random
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Any

import pytest
from alerts.test_backlog_beside_the_other_rules import (
    Run,
    _pass_time,
    _send,
    _store,
)
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_decision_model import AgentBacklog, AlertDecisionQueue
from app.services.core.admin_alert_core_service import AdminAlertCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.outbox import deliver_in
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _back(
    scene: Scene, who: Agent, order: str, stored: Sequence[Run], live: Sequence[Run]
) -> None:
    if order == "live-first":
        await _send(scene, who, live, stored_left=True)
    await _send(scene, who, stored, stored=True)
    if order == "stored-first":
        await _send(scene, who, live)


ORDERS = ["live-first", "stored-first"]


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("sibling_up_at", [50.5, 49.5], ids=["control", "after"])
async def test_first_good_run_a_moment_before_the_siblings(
    db: AsyncSession, wire: Wire, order: str, sibling_up_at: float
) -> None:
    """A replicate check down for both; one is cut. The service comes back (each
    sees it a moment apart), stays up 20 min, then fails again and goes on."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, a, [(61, False)])
    await _send(scene, b, [(60, False)])
    assert wire.told() == ["down"]
    await _send(scene, b, [(sibling_up_at, True)])
    await _send(scene, b, [(40, True)])
    await _send(scene, b, [(20, False)])
    stored = [(50, True), (45, True), (40, True), (30, True), (20, False)]
    await _back(scene, a, order, stored, [(1, False)])
    await _pass_time(scene, 100)
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("cut_fails", [True, False], ids=["control", "sibling-fails"])
async def test_the_outage_that_goes_on_is_the_siblings(
    db: AsyncSession, wire: Wire, order: str, cut_fails: bool
) -> None:
    """Told down (the cut agent's). It passed again in the cut, and 20 min later
    another outage began, which goes on: seen by the cut agent, or by the sibling."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, b, [(61, True)])
    await _send(scene, a, [(60, False)])
    assert wire.told() == ["down"]
    await _send(scene, b, [(40, True)])
    if not cut_fails:
        await _send(scene, b, [(20, False)])
    stored = [(50, True), (40, True), (30, True)]
    await _back(scene, a, order, stored, [(1, not cut_fails)])
    await _pass_time(scene, 100)
    await _send(scene, b, [(0.5, cut_fails)])
    await _send(scene, a, [(0.2, not cut_fails)])
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize("order", ORDERS)
async def test_two_cut_at_once_no_false_end(
    db: AsyncSession, wire: Wire, first: str, order: str
) -> None:
    """Both cut. Between them the check was down without a break; so no recovery,
    whichever agent's backlog is whole first."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, b, [(61, True)])
    await _send(scene, a, [(60, False)])
    # both back; each says more is to follow
    await _send(scene, a, [(1, False)], stored_left=True)
    await _send(scene, b, [(1.1, True)], stored_left=True)
    sent = {
        "a": (a, [(55, False), (50, True), (40, True), (30, False)]),
        "b": (b, [(56, False), (50.5, False), (40.5, False), (29, False), (20, True)]),
    }
    for who, runs in (
        sent[first],
        sent["b" if first == "a" else "a"],
    ):
        await _send(scene, who, runs, stored=True)
    await _pass_time(scene, 100)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("first", ["a", "b"])
async def test_two_cut_at_once_new_outage_on_the_other(
    db: AsyncSession, wire: Wire, first: str
) -> None:
    """a down (told), both cut, a passes again; b fails 20 min later and goes on."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, b, [(61, True)])
    await _send(scene, a, [(60, False)])
    await _send(scene, a, [(1, True)], stored_left=True)
    await _send(scene, b, [(1.1, False)], stored_left=True)
    sent = {
        "a": (a, [(55, False), (50, True), (40, True), (30, True)]),
        "b": (b, [(56, True), (49, True), (39, True), (20, False)]),
    }
    for who, runs in (
        sent[first],
        sent["b" if first == "a" else "a"],
    ):
        await _send(scene, who, runs, stored=True)
    await _pass_time(scene, 100)
    await _send(scene, a, [(0.5, True)])
    await _send(scene, b, [(0.4, False)])
    assert wire.told() == ["down", "up", "down"]


THREE = {"trigger_config": {"consecutive_failures": 3}}


@pytest.mark.parametrize("flaps", [1, 14, 20], ids=["once", "14-min", "20-min"])
async def test_a_flapping_agent_is_waited_for_each_time(
    db: AsyncSession, wire: Wire, flaps: int
) -> None:
    """A link that drops every minute. Each backlog ends (the agent says so) before
    the next begins. The check never fails 3 times in a row: the pass between
    comes in the second stored report."""
    scene = await make_scene(db, alert=THREE)
    a = scene.agents[0]
    await _send(scene, a, [(600, True)])
    for n in range(flaps):
        t = 200 - n * 5
        await _send(
            scene, a, [(t, False), (t - 1, False)], stored=True, stored_left=True
        )
        await _send(scene, a, [(t - 3, False)], stored_left=True)
        assert wire.told() == [], n
        await _send(scene, a, [(t - 2, True)], stored=True)
        await _send(scene, a, [(t - 4, True)])
        await _pass_time(scene, 60)
    await _pass_time(scene, 100)
    assert wire.told() == []


@pytest.mark.parametrize("switched", [False, True], ids=["control", "switched"])
@pytest.mark.parametrize("up", [False, True], ids=["goes-on", "ended"])
async def test_alert_switched_off_and_on_while_results_wait(
    db: AsyncSession, wire: Wire, switched: bool, up: bool
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    await _send(scene, a, [(60, False)])
    await _send(scene, a, [(2, up)], stored_left=True)
    await _send(scene, a, [(50, True), (40, False)], stored=True, stored_left=True)
    if switched:
        await AdminAlertCoreService.set_enabled(db, scene.alert.id, enabled=False)
        await _pass_time(scene, 1)
        await AdminAlertCoreService.set_enabled(db, scene.alert.id, enabled=True)
    await _send(scene, a, [(1, up)], stored=False)
    await _pass_time(scene, 100)
    await _send(scene, a, [(0.5, up)])
    told = wire.told()
    if up:
        assert told == ["down", "up"]
    elif switched:
        assert told in (["down", "down"], ["down", "up", "down"])
    else:
        assert told == ["down", "up", "down"]


@pytest.mark.parametrize("what", ["pause", "delete", "gone", "deselect", "comes"])
@pytest.mark.parametrize("live", [True, False], ids=["with-live", "late-only"])
async def test_sibling_goes_while_it_waits(
    db: AsyncSession, wire: Wire, what: str, live: bool
) -> None:
    """The only recovery was judged while the sibling's results waited."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await _send(scene, b, [(61, True)])
    await _send(scene, a, [(60, False)])
    if live:
        await _send(scene, b, [(3, True)], stored_left=True)
    await _send(scene, b, [(50, True), (40, True)], stored=True, stored_left=True)
    await _send(scene, a, [(2, True)])
    assert wire.told() == ["down"]
    if what == "pause":
        b.approval_status = "paused"
        await db.flush()
    elif what == "delete":
        await db.execute(delete(Agent).where(Agent.id == b.id))
        db.expire_all()
    elif what == "deselect":
        scene.check.agent_selector = {"agent_ids": [a.agent_name]}
        await db.flush()
    elif what == "comes":
        await _send(scene, b, [(1, True)])
    await _pass_time(scene, 100)
    left = await db.scalar(select(func.count()).select_from(AlertDecisionQueue))
    assert left == 0
    now_told = wire.told()
    await _send(scene, a, [(0.5, True)])
    assert (now_told, wire.told()) == (["down", "up"], ["down", "up"])


@pytest.mark.parametrize("silent", [60, 150], ids=["control", "own-interval"])
async def test_an_agents_own_report_interval_is_waited_out(
    db: AsyncSession, wire: Wire, silent: int
) -> None:
    """The agent's own config file has report_interval 180: its first live report
    comes later than the server waits."""
    scene = await make_scene(db)
    a = scene.agents[0]
    await _send(scene, a, [(60, True)])
    said = {"report_interval": 180} if silent > 60 else {}
    await _send(scene, a, [(5, False), (4, False)], stored=True, **said)
    await _pass_time(scene, silent)
    await _send(scene, a, [(1, True)])
    assert wire.told() == []


@pytest.mark.parametrize("said", [float("nan"), float("inf"), -5.0, 0.0])
async def test_an_interval_that_is_no_time_to_wait_fails_no_report(
    db: AsyncSession, wire: Wire, said: float
) -> None:
    """The report is stored and its outage told, whatever the agent says of itself."""
    scene = await make_scene(db)
    a = scene.agents[0]
    await _send(scene, a, [(60, True)])
    await _send(scene, a, [(5, False)], stored=True, report_interval=said)
    await _pass_time(scene, 1000)
    assert wire.told() == ["down"]


def _expected(
    before: dict[str, bool], runs: list[tuple[float, str, bool]]
) -> list[str]:
    state = dict(before)
    down = not all(state.values())
    ended = False
    for _, who, ok in sorted(runs, reverse=True):
        state[who] = ok
        ended = ended or all(state.values())
    final_down = not all(state.values())
    if not down:
        return ["down"] if final_down else []
    if not final_down:
        return ["down", "up"]
    return ["down", "up", "down"] if ended else ["down"]


@pytest.mark.parametrize("seed", range(120))
async def test_two_cut_at_random(db: AsyncSession, wire: Wire, seed: int) -> None:
    rng = random.Random(seed)
    scene = await make_scene(db, agents=2, mode="replicate")
    names = dict(zip("ab", scene.agents, strict=True))
    before = {n: rng.random() < 0.5 for n in "ab"}
    for i, n in enumerate("ab"):
        await _send(scene, names[n], [(100 - i, before[n])])
    every: list[tuple[float, str, bool]] = []
    todo: dict[str, list[tuple[list[Run], dict[str, Any]]]] = {}
    for i, n in enumerate("ab"):
        ago = sorted(rng.sample(range(5, 90), 6), reverse=True)
        runs = [(m + i / 10, rng.random() < 0.6) for m in ago]
        live = (1 + i / 10, rng.random() < 0.5)
        every += [(m, n, ok) for m, ok in [*runs, live]]
        sends = [
            ([live], {"stored_left": True}),
            (runs[:3], {"stored": True, "stored_left": True}),
            (runs[3:], {"stored": True}),
        ]
        todo[n] = sends
    while any(todo.values()):
        n = rng.choice([k for k, v in todo.items() if v])
        runs_, said = todo[n].pop(0)
        await _send(scene, names[n], runs_, **said)
    await _pass_time(scene, 100)
    assert wire.told() == _expected(before, every), every


async def test_a_row_an_earlier_release_queues_is_decided_beside_waiting_ones(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    a = scene.agents[0]
    await _store(db, a, [(2, False)], check=scene.check, stored_left=True)
    # what the earlier release writes on the new schema
    await db.execute(
        text(
            "INSERT INTO alert_decision_queue (check_id, result_timestamp)"
            " VALUES (:c, :t) ON CONFLICT DO NOTHING"
        ),
        {"c": scene.check.id, "t": utc_now() - timedelta(minutes=1)},
    )
    await deliver_in(db)
    assert await db.scalar(select(func.count()).select_from(AlertDecisionQueue)) == 1
    assert await db.scalar(select(func.count()).select_from(AgentBacklog)) == 1
    await _pass_time(scene, 100)
    assert wire.told() == ["down"]
