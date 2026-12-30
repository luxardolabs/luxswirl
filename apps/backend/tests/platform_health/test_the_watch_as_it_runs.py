"""The watch as the server runs it: the loops that say they work, the scheduler's pass
with one alert that cannot be decided, and what happens between a decision and its
delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.background import (
    alert_decision_worker,
    alive_call_worker,
    notification_delivery_worker,
)
from app.core import pass_beats
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.enum_model import NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.services.core import platform_watch_core_service
from app.services.core.platform_watch_core_service import PlatformWatchCoreService
from app.services.core.scheduler_core_service import SchedulerCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.maintenance import close_window, open_window
from fixtures.outbox import deliver_in
from fixtures.platform import Platform, make_platform, minutes_ago, platform_alert
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

MAIL = "mail.example.test"


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def _no_loops() -> Iterator[None]:
    pass_beats.forget()
    yield
    pass_beats.forget()


# ── The loops ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize(
    ("loop", "module", "work", "start", "stop"),
    [
        (
            pass_beats.DECISIONS,
            alert_decision_worker,
            "decide_queued_alerts",
            alert_decision_worker.start_alert_decision_worker,
            alert_decision_worker.stop_alert_decision_worker,
        ),
        (
            pass_beats.DELIVERIES,
            notification_delivery_worker.DeliveryPool,
            "fill",
            notification_delivery_worker.start_notification_delivery_worker,
            notification_delivery_worker.stop_notification_delivery_worker,
        ),
    ],
    ids=["decisions", "deliveries"],
)
async def test_a_loop_beats_for_a_pass_that_ended_well_and_no_other(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    loop: str,
    module: Any,
    work: str,
    start: Any,
    stop: Any,
    fails: bool,
) -> None:
    passes = 0

    async def one_pass(*_: Any) -> int:
        nonlocal passes
        passes += 1
        if fails:
            raise RuntimeError("every pass")
        return 0

    beats: list[str] = []
    monkeypatch.setattr(module, work, one_pass)
    monkeypatch.setattr(pass_beats, "beat", beats.append)
    for worker in (alert_decision_worker, notification_delivery_worker):
        monkeypatch.setattr(worker, "_POLL_IDLE_SECONDS", 0.01)
        monkeypatch.setattr(worker, "_POLL_ERROR_BACKOFF_SECONDS", 0.01)
    start()
    async with asyncio.timeout(10):
        while passes < 4:
            await asyncio.sleep(0.01)
    await stop()

    assert set(beats) == {loop}
    # The one as it starts, and one a pass.
    assert len(beats) == 1 if fails else len(beats) >= 3


async def test_the_alive_loop_goes_on_past_a_look_that_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    looks = 0

    async def look() -> bool:
        nonlocal looks
        looks += 1
        raise OSError("the database is gone")

    monkeypatch.setattr(alive_call_worker, "LOOK_SECONDS", 0.01)
    monkeypatch.setattr(
        alive_call_worker.AliveCallCoreService, "call_when_due", staticmethod(look)
    )
    alive_call_worker.start_alive_call_worker()
    async with asyncio.timeout(10):
        while looks < 3:
            await asyncio.sleep(0.01)
    await alive_call_worker.stop_alive_call_worker()


# ── The scheduler's pass ─────────────────────────────────────────────────────


async def test_an_alert_that_cannot_be_decided_stops_no_other_and_is_an_error(
    worker_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its errors are what has the run recorded as failed, which stops the alive call."""
    async with worker_db() as db:
        platform = await make_platform(
            db, dead_letters_grew_at=utc_now(), dead_letter_count=1
        )
        bad, _ = await platform_alert(db, "bad.example.test", name="bad")
        good, _ = await platform_alert(db, MAIL, name="good")
        bad_id, good_id = bad.id, good.id
        assert platform.agent.id
        await db.commit()
    decide = PlatformWatchCoreService._decide_alert

    async def one_breaks(db: AsyncSession, alert: Any, *rest: Any) -> Any:
        if alert.id == bad_id:
            await db.execute(text("SELECT 1 / 0"))
        return await decide(db, alert, *rest)

    monkeypatch.setattr(
        platform_watch_core_service.PlatformWatchCoreService,
        "_decide_alert",
        staticmethod(one_breaks),
    )
    counts = await SchedulerCoreService().job_functions["watch_platform"]()

    assert (counts["opened"], counts["notified"], counts["errors"]) == (1, 1, 1)
    async with worker_db() as db:
        (row,) = (await db.scalars(select(NotificationLog))).all()
        assert (row.alert_id, row.status) == (good_id, NotificationStatus.PENDING)


async def test_a_start_that_reached_nobody_is_told_again_by_the_next_pass(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """Each step of a pass in a transaction of its own, as the scheduler runs it."""
    async with worker_db() as db:
        await make_platform(db, dead_letters_grew_at=utc_now(), dead_letter_count=1)
        await platform_alert(db, MAIL)
        await db.commit()
    watch = SchedulerCoreService().job_functions["watch_platform"]
    assert (await watch())["notified"] == 1
    async with worker_db() as db:
        await db.execute(
            update(NotificationLog).values(
                status=NotificationStatus.FAILED,
                attempts=5,
                sent_at=minutes_ago(90),
                delivered_at=minutes_ago(80),
            )
        )
        await db.commit()
    counts = await watch()
    assert (counts["notified"], counts["errors"]) == (1, 0)


async def test_a_problem_of_a_later_release_is_left_to_it(db: AsyncSession) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    await db.execute(text("UPDATE platform_problems SET kind = 'disk_nearly_full'"))
    db.expire_all()
    await platform.watch(60, container_processes=1)
    problem = await platform.problem()
    assert (problem.kind, problem.ended_at) == (None, None)


async def test_a_problem_long_over_is_forgotten(db: AsyncSession) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    for held in (900, 900, 1, 1, 1):
        await platform.watch(6, container_processes=held)
    assert (await platform.problem()).ended_at is not None
    await platform.watch(60 * 24 * 89)
    assert len(await platform.problems()) == 1
    await platform.watch(60 * 24 * 2)
    assert await platform.problems() == []


# ── Between a decision and its delivery ──────────────────────────────────────


async def _decided(db: AsyncSession, platform: Platform) -> None:
    """The start of a problem, queued and not yet sent."""
    now = platform.now
    platform.agent.container_processes = 900
    platform.agent.last_seen = utc_now()
    await db.flush()
    await PlatformWatchCoreService.observe(db, now - timedelta(minutes=6))
    counts = await PlatformWatchCoreService.observe(db, now)
    for notice in await PlatformWatchCoreService.decide(db, now, counts):
        await PlatformWatchCoreService.record(db, notice, counts)
    await db.flush()


async def test_a_snooze_before_the_delivery_holds_it_too(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    await _decided(db, platform)
    problem = await platform.problem()
    problem.snoozed_until = utc_now() + timedelta(minutes=5)
    await deliver_in(db)
    assert wire.got == []

    problem.snoozed_until = minutes_ago(1)
    await platform.watch(1)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("ended_inside", [True, False])
async def test_a_window_opened_before_the_delivery_puts_it_off(
    db: AsyncSession, wire: Wire, ended_inside: bool
) -> None:
    """Decided as the window opens: told after it if the problem goes on, and nobody
    hears of one that was over by then."""
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    platform.now = minutes_ago(40)
    await _decided(db, platform)
    window = await open_window(db, agents=[platform.agent.id], since=1)
    await deliver_in(db)
    assert wire.got == []
    if ended_inside:
        problem = await platform.problem()
        problem.ended_at = utc_now()
        platform.agent.container_processes = 1
    await close_window(db, window)
    # Asked again a while later, by the delivery's own clock.
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.status == NotificationStatus.PENDING)
        .values(next_attempt_at=minutes_ago(1))
    )
    await deliver_in(db)
    assert wire.told() == ([] if ended_inside else ["down"])


async def test_the_log_keeps_every_word_on_a_problem_that_goes_on(
    db: AsyncSession, wire: Wire
) -> None:
    """Else its end, months later, would find nobody told of its start. And on one that
    is over, for as long as that may still have to be told."""
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    # A provider's, a job's or a queue's names no agent.
    await db.execute(
        update(NotificationLog).values(
            sent_at=minutes_ago(60 * 24 * 100), agent_id=None
        )
    )
    assert await NotificationLogCRUD.delete_older_than(db, minutes_ago(60)) == 0
    for days, gone in ((29, 0), (31, 1)):
        (await platform.problem()).ended_at = utc_now() - timedelta(days=days)
        await db.flush()
        assert await NotificationLogCRUD.delete_older_than(db, minutes_ago(60)) == gone


# ── Two problems of one agent ────────────────────────────────────────────────


async def _two_of_one_agent(db: AsyncSession, wire: Wire) -> tuple[Platform, Any]:
    """An agent that lost results, told of, and then ran near a limit."""
    platform = await make_platform(
        db,
        container_process_limit=1000,
        dead_letters_grew_at=utc_now(),
        dead_letter_count=1,
    )
    _, (mail,) = await platform_alert(db, MAIL)
    await platform.watch()
    return platform, mail


async def test_one_whose_delivery_waits_holds_up_no_other_of_its_agent(
    db: AsyncSession, wire: Wire
) -> None:
    wire.dead = {MAIL}
    platform, _ = await _two_of_one_agent(db, wire)
    assert wire.got == []
    wire.dead = set()
    await platform.watch(container_processes=900)
    await platform.watch(6)
    ((_, said),) = wire.got
    assert "Holds 900" in (said.detail or "")


async def test_one_that_reached_nobody_is_told_again_whatever_another_did(
    db: AsyncSession, wire: Wire
) -> None:
    platform, _ = await _two_of_one_agent(db, wire)
    assert wire.told() == ["down"]
    wire.dead = {MAIL}
    await platform.watch(container_processes=900)
    await platform.watch(6)
    second = (await platform.problems())[-1]
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.platform_problem_id == second.id)
        .values(
            status=NotificationStatus.FAILED,
            sent_at=minutes_ago(61),
            delivered_at=minutes_ago(61),
        )
    )
    db.expire_all()
    wire.dead = set()
    await platform.watch(1)
    assert [said.detail for _, said in wire.got][1:] == [second.detail]


async def test_two_told_late_do_not_both_take_the_room_a_rate_limit_left(
    db: AsyncSession, wire: Wire
) -> None:
    """The third is asked again at the next pass, not written down as limited anew."""
    platform, mail = await _two_of_one_agent(db, wire)
    mail.rate_limit_count, mail.rate_limit_window_minutes = 1, 60
    platform.agent.last_future_refusal_at = utc_now()
    platform.agent.future_refused_count = 1
    platform.agent.stored_reports_count = 5
    platform.agent.stored_reports_oldest_timestamp = 1
    await platform.watch(container_processes=900)
    await platform.watch(16)
    logs = select(NotificationLog).order_by(NotificationLog.decision_seq)
    limited = NotificationStatus.RATE_LIMITED
    assert [row.status for row in await db.scalars(logs)][1:] == [limited, limited]

    await db.execute(
        update(NotificationLog).values(
            sent_at=minutes_ago(70), delivered_at=minutes_ago(70)
        )
    )
    db.expire_all()
    await platform.watch(1)
    sent = NotificationStatus.SENT
    rows = [row.status for row in await db.scalars(logs)]
    assert rows == [sent, limited, limited, sent]
