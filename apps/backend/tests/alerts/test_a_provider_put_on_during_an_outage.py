"""A provider put on an alert while an outage goes on: owed the first notice while nobody
was told, else told when a reminder would be due or with what another is sent. What a
provider that refuses is sent holds up no other."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_result_model import CheckResult
from app.models.notification_log_model import NotificationLog
from app.models.platform_problem_model import PlatformProblem
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import (
    FIRST,
    SECOND,
    Scene,
    Wire,
    make_scene,
    open_wire,
    refused,
    second_provider,
)
from fixtures.factories import (
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.outbox import deliver_in
from fixtures.platform import age_words, make_platform, platform_alert
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

THIRD = "third.example.test"
KINDS = [
    "status_change",
    "repeated_failure",
    "threshold",
    "ssl_cert_expiry",
    "no_data",
    "agent_offline",
]
CONFIGS = {
    "threshold": {"metric": "latency_ms", "operator": ">", "value": 1},
    "ssl_cert_expiry": {"days_thresholds": [30]},
    "no_data": {"missed_intervals": 3},
    "agent_offline": {"missed_intervals": 3},
}
Judge = Callable[[int], Awaitable[None]]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _going_on(db: AsyncSession, kind: str, **alert: Any) -> tuple[Scene, Judge]:
    """An alert of `kind` whose outage goes on, and what has it judged for the nth time."""
    over = {"trigger_config": CONFIGS[kind]} if kind in CONFIGS else {}
    scene = await make_scene(db, alert={"trigger_type": kind, **over, **alert})
    start = utc_now() - timedelta(minutes=50)
    if kind in ("no_data", "agent_offline"):
        scene.check.created_at = utc_now() - timedelta(days=1)
        # An agent offline is its own silence; a check's needs its agent here.
        gone = timedelta(hours=5 if kind == "agent_offline" else 0)
        scene.agents[0].last_seen = utc_now() - gone
        await db.flush()

    async def judge(n: int) -> None:
        at = start + timedelta(minutes=n)
        if kind in ("no_data", "agent_offline"):
            await SilenceAlertCoreService.evaluate(db)
        else:
            await scene.store(scene.agents[0], at, kind in CONFIGS)
        if kind == "ssl_cert_expiry":
            metrics = {"response": {"ssl_certificate": {"days_until_expiration": 20}}}
            await db.execute(
                update(CheckResult)
                .where(CheckResult.timestamp == at)
                .values(metrics=json.dumps(metrics))
            )
            for row in list(db.identity_map.values()):
                if isinstance(row, CheckResult):
                    db.expire(row)
        await deliver_in(db)
        await refused(db)

    return scene, judge


@pytest.mark.parametrize("first_works", [True, False], ids=["works", "refuses"])
@pytest.mark.parametrize("kind", KINDS)
async def test_it_is_told_whatever_the_other_provider_does(
    db: AsyncSession, wire: Wire, kind: str, first_works: bool
) -> None:
    """A reminder is due every two hours; the other provider is tried every hour."""
    scene, judge = await _going_on(db, kind, resend_interval_minutes=120)
    if not first_works:
        wire.dead.add(FIRST)
    await judge(0)
    await second_provider(scene)
    for n in range(1, 6):
        await scene.age_log(31)
        await judge(n)
    assert wire.told(SECOND) == ["down"] * (1 if first_works else 2)
    assert wire.told(FIRST) == ["down"] * (2 if first_works else 0)


@pytest.mark.parametrize("kind", KINDS)
async def test_it_is_owed_the_first_notice_while_nobody_was_told(
    db: AsyncSession, wire: Wire, kind: str
) -> None:
    """At the next result or pass, once, on an alert that never resends."""
    scene, judge = await _going_on(db, kind)
    wire.dead.add(FIRST)
    await judge(0)
    await second_provider(scene)
    await judge(1)
    assert wire.told(SECOND) == ["down"]
    for n in range(2, 5):
        await scene.age_log(61)
        await judge(n)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("kind", KINDS)
async def test_an_alert_that_never_resends_tells_it_nothing_once_somebody_was_told(
    db: AsyncSession, wire: Wire, kind: str
) -> None:
    scene, judge = await _going_on(db, kind)
    await judge(0)
    await second_provider(scene)
    for n in range(1, 5):
        await scene.age_log(61)
        await judge(n)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], [])


async def test_by_the_checks_own_count_past_one_that_refuses(
    db: AsyncSession, wire: Wire
) -> None:
    """The first provider was told and refuses its reminders: the count goes on from
    what reached it."""
    scene = await make_scene(db, resend_notification_after=4)
    start = utc_now() - timedelta(minutes=50)
    await scene.fail(start, 0, 0)
    wire.dead.add(FIRST)
    await scene.fail(start, 1, 2)
    await second_provider(scene)
    await scene.fail(start, 3, 3)
    assert wire.told(SECOND) == []
    await scene.fail(start, 4, 4)
    assert wire.told(SECOND) == ["down"]


async def test_two_reminded_in_turn_leave_it_its_own(
    db: AsyncSession, wire: Wire
) -> None:
    """Two providers told twenty minutes apart are each reminded every thirty, so a
    reminder is never thirty minutes old: it is told with the next."""
    scene = await make_scene(db, alert={"resend_interval_minutes": 30})
    second = await second_provider(scene)
    start = utc_now() - timedelta(minutes=50)
    second.is_enabled = False
    await scene.fail(start, 0, 0)
    await scene.age_log(20)
    second.is_enabled = True
    await scene.fail(start, 1, 1)
    assert (wire.told(FIRST), wire.told(SECOND)) == (["down"], ["down"])
    third = make_notification_provider(config={"post_url": f"https://{THIRD}/hook"})
    db.add(third)
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=scene.alert.id, notification_provider_id=third.id
        )
    )
    await db.flush()
    await scene.age_log(5)
    await scene.fail(start, 2, 2)
    assert wire.told(THIRD) == []
    await scene.age_log(6)
    await scene.fail(start, 3, 3)
    assert (wire.told(FIRST), wire.told(THIRD)) == (["down"] * 2, ["down"])
    await scene.fail(start, 4, 4)
    assert wire.told(THIRD) == ["down"]


@pytest.mark.parametrize("first_works", [True, False], ids=["works", "refuses"])
@pytest.mark.parametrize("resend", [None, 120])
async def test_a_problem_of_luxswirls_own(
    db: AsyncSession, wire: Wire, first_works: bool, resend: int | None
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    alert, _ = await platform_alert(
        db,
        FIRST,
        resend_interval_minutes=resend,
        trigger_config={"conditions": ["agent_near_limit"]},
    )
    if not first_works:
        wire.dead.add(FIRST)
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    await refused(db)
    joined = make_notification_provider(config={"post_url": f"https://{SECOND}/hook"})
    db.add(joined)
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=joined.id
        )
    )
    problem = await platform.problem()
    for _ in range(5):
        await age_words(db, problem.id, minutes=31)
        await platform.watch(1)
        await refused(db)
    told = wire.told(SECOND)
    if resend is None:
        assert told == ([] if first_works else ["down"])
    else:
        assert told == ["down"] * (1 if first_works else 2)


async def test_a_provider_that_fails_has_no_other_tried_at_every_pass(
    db: AsyncSession, wire: Wire
) -> None:
    """The problem is one provider's own, never told through it; the other refuses it,
    so it is tried once an hour."""
    platform = await make_platform(db)
    alert, (failing, _) = await platform_alert(db, FIRST, SECOND)
    now = utc_now()
    db.add_all(
        NotificationLog(
            alert_id=alert.id,
            notification_provider_id=failing.id,
            check_id=None,
            status="failed",
            error_message="SMTPConnectError",
            attempts=5,
            sent_at=now - timedelta(minutes=ago),
            delivered_at=now - timedelta(minutes=ago),
        )
        for ago in (50, 40, 30, 20)
    )
    await db.flush()
    wire.dead.add(SECOND)
    for _ in range(6):
        await platform.watch(1)
        await refused(db)
    about = (
        select(func.count())
        .select_from(NotificationLog)
        .join(
            PlatformProblem, PlatformProblem.id == NotificationLog.platform_problem_id
        )
        .where(PlatformProblem.subject_id == failing.id)
    )
    assert await db.scalar(about) == 1


@pytest.mark.parametrize("providers", [2, 12])
async def test_what_a_full_rate_limit_costs_does_not_grow_with_the_providers(
    db: AsyncSession, wire: Wire, providers: int
) -> None:
    """Each is owed its first notice, and its limit is full: one count for them all."""
    scene = await make_scene(db)
    rows = [scene.provider]
    rows += [await second_provider(scene) for _ in range(providers - 1)]
    for row in rows:
        row.is_enabled = False
    start = utc_now() - timedelta(minutes=50)
    await scene.fail(start, 0, 0)
    other = await make_scene(db)
    for row in rows:
        row.is_enabled = True
        row.rate_limit_count, row.rate_limit_window_minutes = 1, 60
        db.add(
            NotificationLog(
                alert_id=other.alert.id,
                notification_provider_id=row.id,
                check_id=other.check.id,
                status="sent",
                reached=True,
                sent_at=utc_now(),
                delivered_at=utc_now(),
            )
        )
    await db.flush()
    reads: list[str] = []

    def note(*args: Any) -> None:
        if args[2].startswith("SELECT") and "SKIP LOCKED" not in args[2]:
            reads.append(args[2])

    engine = db.sync_session.get_bind().engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        await scene.fail(start, 1, 1)
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert wire.told() == []
    limits = [sql for sql in reads if "count(*)" in sql and "coalesce(" in sql]
    assert len(limits) == 1, limits
    rows[0].rate_limit_count = 2
    await scene.fail(start, 2, 2)
    assert len(wire.told()) == 1
