"""What an attacker found in maintenance windows, each a notification lost, false or sent
twice, and random runs of a check held against an account of what should be told."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.background.alert_decision_worker import (
    decide_queued_alerts,
    judge_released_alerts,
)
from app.background.notification_delivery_worker import deliver_due_notifications
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.enum_model import MaintenanceWindowKind, UserRole
from app.schemas.maintenance_window_schema import MaintenanceWindowUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.maintenance import close_window, holds, look_in, open_window, release_in
from fixtures.outbox import decide_committed, deliver_committed, deliver_in
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _run(scene: Scene, ago: float, ok: bool, who: Agent | None = None) -> None:
    await scene.report(who or scene.agents[0], utc_now() - timedelta(minutes=ago), ok)


@pytest.mark.parametrize("how", ["control", "pause", "disable", "archive"])
async def test_an_agent_taken_out_inside_the_window(
    db: AsyncSession, wire: Wire, how: str
) -> None:
    scene = await make_scene(db)
    window = await open_window(db, agents=[scene.agents[0].id])
    await _run(scene, 30, False)
    who = scene.agents[0].id
    if how == "pause":
        await AgentCoreService.pause_agent(db, who)
    elif how == "disable":
        await AgentCoreService.disable_agent(db, who)
    elif how == "archive":
        await AgentCoreService.archive_agent(db, who)
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == (["down"] if how == "control" else [])


@pytest.mark.parametrize("interval", [10, 60])
async def test_the_end_measured_inside_is_still_in_the_agent(
    db: AsyncSession, wire: Wire, interval: int
) -> None:
    scene = await make_scene(db)
    agent = scene.agents[0]
    agent.report_interval = interval
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 100 / 60, False)
    # Closed 35 s ago; the check passed 45 s ago, inside it.
    up_at = utc_now() - timedelta(seconds=45)
    await close_window(db, window, ago=35 / 60)
    if interval == 10:
        await scene.report(agent, up_at, True)
    await look_in(db)
    assert await release_in(db, waited=0.6) == 0
    if interval == 60:
        await scene.report(agent, up_at, True)
    await release_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("how", ["ended", "deleted", "uncovers"])
async def test_a_window_taken_away_as_the_check_came_back(
    db: AsyncSession, wire: Wire, how: str
) -> None:
    scene = await make_scene(db)
    window = await open_window(db, checks=[scene.check.id], tags=["x"])
    await _run(scene, 1, False)
    up_at = utc_now() - timedelta(seconds=5)
    if how == "ended":
        await MaintenanceWindowCoreService.end_window(db, window.id, "ed")
    elif how == "deleted":
        await MaintenanceWindowCoreService.delete_window(db, window.id, "ed")
    else:
        await MaintenanceWindowCoreService.update_window(
            db, window.id, MaintenanceWindowUpdate(check_ids=[]), "ed"
        )
    await look_in(db)  # the worker's next look, within 5 s
    await scene.report(scene.agents[0], up_at, True)  # the agent's next report
    await release_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
@pytest.mark.parametrize("pending", [False, True])
async def test_a_put_off_notice_hides_the_siblings_outage(
    db: AsyncSession, wire: Wire, pending: bool, mode: str
) -> None:
    scene = await make_scene(db, agents=2, mode=mode)
    if mode == "replicate":
        covered, other = scene.agents
        await _run(scene, 95, True, other)
    else:
        covered, other = scene.owner_and_other()
    if pending:
        wire.dead.add(FIRST)
        await _run(scene, 90, False, covered)
        wire.dead.clear()
    await open_window(db, agents=[covered.id])
    if not pending:
        await _run(scene, 50, False, covered)
    if mode == "distribute":
        covered.status = "offline"
        await db.flush()
    for ago in (30, 20, 10, 0):
        await _run(scene, ago, False, other)
        await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    assert wire.told() == ["down"]


@pytest.mark.parametrize("resend", [None, 5])
async def test_the_end_of_the_first_outage_with_reminders(
    db: AsyncSession, wire: Wire, resend: int | None
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": resend})
    await _run(scene, 90, False)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, True)
    await _run(scene, 20, False)
    await scene.age_log(10)
    assert wire.told() == ["down"]
    await close_window(db, window, ago=0.25)
    await _run(scene, 0, False)
    assert await look_in(db) == 0
    await close_window(db, window, ago=1)
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("zone", ["UTC", "US/Gone"])
async def test_an_unreadable_window_stops_no_other_alert(
    db: AsyncSession, wire: Wire, zone: str
) -> None:
    scene = await make_scene(db)
    await open_window(
        db,
        tags=["elsewhere"],
        kind=MaintenanceWindowKind.WEEKLY,
        starts_at=None,
        ends_at=None,
        days=["monday"],
        start_time="22:00",
        duration_minutes=60,
        time_zone=zone,
    )
    await scene.store(scene.agents[0], utc_now(), False)
    await deliver_in(db)
    assert wire.told() == ["down"]


async def test_one_of_two_covered_agents_taken_out_of_the_window(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    window = await open_window(db, agents=[a.id, b.id])
    await _run(scene, 30, False, a)
    await _run(scene, 29, False, b)
    await MaintenanceWindowCoreService.update_window(
        db,
        window.id,
        MaintenanceWindowUpdate(agent_ids=[a.id]),
        "ed",
    )
    await release_in(db)
    assert wire.told() == ["down"]
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down"]
    assert await holds(db, still=True) == []


@pytest.mark.parametrize("resend", [None, 5])
async def test_a_put_off_notice_is_told_once(
    db: AsyncSession, wire: Wire, resend: int | None
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": resend})
    wire.dead.add(FIRST)
    await _run(scene, 70, False)
    wire.dead.clear()
    window = await open_window(db, checks=[scene.check.id])
    await scene.age_log(60)
    await _run(scene, 30, False)
    await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    await close_window(db, window)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    await deliver_in(db, now=utc_now() + timedelta(minutes=20))
    assert wire.told() == ["down"]


@pytest.mark.parametrize("resend", [None, 5])
async def test_an_agents_put_off_notice_is_told_once(
    db: AsyncSession, wire: Wire, resend: int | None
) -> None:
    scene = await make_scene(
        db,
        alert={
            "trigger_type": "agent_offline",
            "trigger_config": {"missed_intervals": 3},
            "resend_interval_minutes": resend,
        },
    )
    scene.agents[0].last_seen = utc_now() - timedelta(hours=3)
    await db.flush()
    await SilenceAlertCoreService.evaluate(db)
    window = await open_window(db, agents=[scene.agents[0].id])
    await deliver_in(db)
    await scene.age_log(60)
    await SilenceAlertCoreService.evaluate(db)
    await close_window(db, window)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    await deliver_in(db, now=utc_now() + timedelta(minutes=20))
    assert wire.told() == ["down"]


@pytest.mark.parametrize("pending", [False, True])
async def test_a_put_off_recovery_hides_a_siblings_new_outage(
    db: AsyncSession, wire: Wire, pending: bool
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    covered, other = scene.agents
    await _run(scene, 95, True, other)
    await _run(scene, 90, False, covered)
    if pending:
        wire.dead.add(FIRST)
    await _run(scene, 80, True, covered)
    wire.dead.clear()
    await open_window(db, agents=[covered.id])
    for ago in (30, 20, 10):
        await _run(scene, ago, False, other)
        await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("back", ["before", "after"])
async def test_an_outage_over_inside_that_the_cut_off_agent_tells_of_late(
    db: AsyncSession, wire: Wire, back: str
) -> None:
    scene = await make_scene(db)
    agent = scene.agents[0]
    window = await open_window(db, agents=[agent.id])
    await _run(scene, 20, False)
    agent.last_seen = utc_now() - timedelta(minutes=19)
    agent.status = "offline"
    await db.flush()
    if back == "before":
        await _run(scene, 18, True)
    await close_window(db, window)
    # Not heard since the end: it is waited for, a while.
    await release_in(db, heard=False)
    if back == "after":
        await _run(scene, 18, True)
    assert wire.told() == []


async def test_an_agent_that_never_comes_back_is_not_waited_for_without_end(
    db: AsyncSession, wire: Wire
) -> None:
    """Its last word was that the check is down."""
    scene = await make_scene(db)
    window = await open_window(db, agents=[scene.agents[0].id])
    await _run(scene, 20, False)
    scene.agents[0].last_seen = utc_now() - timedelta(minutes=19)
    await close_window(db, window)
    await release_in(db, heard=False)
    assert wire.told() == []
    await release_in(db, heard=False, waited=4)
    assert wire.told() == ["down"]


async def test_several_workers_at_a_windows_end_tell_once(
    worker_db: async_sessionmaker[AsyncSession], wire: Wire
) -> None:
    async with worker_db() as db:
        scene = await make_scene(db)
        window = await open_window(db, checks=[scene.check.id])
        await scene.store(scene.agents[0], utc_now() - timedelta(minutes=30), False)
        await db.commit()
    await decide_committed()
    async with worker_db() as db:
        window = await db.merge(window)
        await close_window(db, window)
        await Scene(db, scene.agents, scene.check, scene.alert, scene.provider).store(
            scene.agents[0], utc_now(), False
        )
        await db.commit()
    for _ in range(4):
        await asyncio.gather(
            judge_released_alerts(),
            decide_queued_alerts(),
            judge_released_alerts(),
            deliver_due_notifications(now=utc_now()),
            decide_queued_alerts(),
        )
    await deliver_committed()
    assert wire.told() == ["down"]


@pytest.mark.parametrize("whole", [True, False])
async def test_explain_names_a_window_on_one_of_the_agents(
    db: AsyncSession, wire: Wire, whole: bool
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    await open_window(db, agents=[a.id, b.id] if whole else [a.id])
    now = utc_now()
    await scene.report(b, now - timedelta(minutes=2), True)
    await scene.report(a, now - timedelta(minutes=1), False)
    assert wire.told() == []
    said = await InsightCoreService.explain_alerts(db, UserRole.ADMIN, scene.check.id)
    assert "patch night" in said.model_dump_json()


@pytest.mark.parametrize("which", ["control", "newer"])
async def test_an_edit_of_an_ended_weekly_window_does_not_reopen_it(
    db: AsyncSession, wire: Wire, which: str
) -> None:
    """Ended for tonight; then only its length for the weeks to come is changed."""
    scene = await make_scene(db)
    now = utc_now()
    start = now - timedelta(hours=1)
    window = await open_window(
        db,
        checks=[scene.check.id],
        kind=MaintenanceWindowKind.WEEKLY,
        starts_at=None,
        ends_at=None,
        days=[start.strftime("%A").lower()],
        start_time=start.strftime("%H:%M"),
        duration_minutes=240,
    )
    await MaintenanceWindowCoreService.end_window(db, window.id, "ed")
    changes = {"name": "other"} if which == "control" else {"duration_minutes": 300}
    served = await MaintenanceWindowCoreService.update_window(
        db, window.id, MaintenanceWindowUpdate.model_validate(changes), "ed"
    )
    assert served.state.value == "upcoming"


class Oracle:
    """What a replicate check of two agents should tell; agent 0 is covered."""

    def __init__(self, recover: bool) -> None:
        self.latest: dict[int, bool] = {}
        self.told: list[str] = []
        self.down_told = False
        self.owed = False
        self.recover = recover

    def _tell(self, down: bool) -> None:
        if down and not self.down_told:
            self.told.append("down")
            self.down_told, self.owed = True, False
        elif not down and self.down_told:
            if self.recover:
                self.told.append("up")
            self.down_told = self.owed = False

    def see(self, who: int, ok: bool, *, inside: bool) -> None:
        self.latest[who] = ok
        up = all(self.latest.values())
        if not inside:
            self._tell(not up)
        elif up and (who == 1 or not self.recover):
            self._tell(False)
        elif up:
            self.owed = self.owed or self.down_told
        elif not self.latest.get(1, True) and who == 1:
            if self.owed:
                self._tell(False)
            self._tell(True)

    def close(self) -> None:
        if self.owed:
            self._tell(False)
        if self.latest:
            self._tell(not all(self.latest.values()))


@pytest.mark.parametrize("seed", range(3))
async def test_random_runs_with_one_agent_covered(
    db: AsyncSession, wire: Wire, seed: int
) -> None:
    rng = random.Random(f"part{seed}")
    wrong: list[Any] = []
    for _ in range(25):
        recover = rng.random() < 0.8
        scene = await make_scene(
            db, agents=2, mode="replicate", alert={"notify_on_recovery": recover}
        )
        wire.got.clear()
        oracle = Oracle(recover)

        def some(least: int, most: int) -> list[tuple[int, bool]]:
            return [
                (rng.randrange(2), rng.random() < 0.5)
                for _ in range(rng.randint(least, most))
            ]

        before, inside, after = some(0, 3), some(1, 6), some(0, 3)
        now = utc_now()

        async def run(runs: list[tuple[int, bool]], ago: float, step: float) -> None:
            for n, (who, ok) in enumerate(runs):
                await scene.report(
                    scene.agents[who], now - timedelta(minutes=ago - n * step), ok
                )

        await run(before, 90, 1)
        for who, ok in before:
            oracle.see(who, ok, inside=False)
        window = await open_window(db, agents=[scene.agents[0].id])
        await run(inside, 40, 1)
        for who, ok in inside:
            oracle.see(who, ok, inside=True)
        at_end = (list(wire.told()), list(oracle.told))
        await close_window(db, window)
        await release_in(db)
        oracle.close()
        await run(after, 0.5, 0.1)
        for who, ok in after:
            oracle.see(who, ok, inside=False)
        if wire.told() != oracle.told:
            wrong.append(
                (recover, before, inside, after, at_end, wire.told(), oracle.told)
            )
    assert wrong == []
    assert await holds(db, still=True) == []
