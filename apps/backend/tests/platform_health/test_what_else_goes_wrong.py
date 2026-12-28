"""Results lost, a provider or a job that fails, and alerts nobody decides or sends."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from app.core import pass_beats
from app.core.datetime_utils import utc_now
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.models.agent_model import Agent
from app.models.alert_decision_model import AlertDecisionQueue
from app.models.enum_model import (
    NotificationStatus,
    PlatformProblemKind,
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.notification_log_model import NotificationLog
from app.models.scheduler_model import JobConfiguration
from app.schemas.agent_schema import AgentHeartbeat
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.platform_watch_core_service import PlatformWatchCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import make_check
from fixtures.platform import make_platform, minutes_ago, platform_alert
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MAIL, HOOK = "mail.example.test", "hook.example.test"


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def _no_loops() -> Iterator[None]:
    pass_beats.forget()
    yield
    pass_beats.forget()


async def _beat(db: AsyncSession, agent: Agent, **figures: Any) -> None:
    """A heartbeat of the agent's, taken as the server takes one."""
    await AgentCoreService.process_heartbeat(
        db,
        agent.id,
        AgentHeartbeat.model_validate(
            {
                "agent_id": str(agent.id),
                "timestamp": utc_now().isoformat(),
                "status": "online",
                **figures,
            }
        ),
        using_agent_key=True,
        verified_key_hash=agent.api_key_hash,
        verified_secret_hash=None,
    )


# ── An agent losing results ──────────────────────────────────────────────────


async def test_dead_letters_are_told_when_they_grow_and_not_for_ever(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    agent = platform.agent
    # Two from long ago, first heard of now: nothing says that they are new.
    await _beat(db, agent, dead_letter_count=2)
    await platform.watch()
    assert wire.got == []

    await _beat(db, agent, dead_letter_count=3)
    await platform.watch(1)
    assert wire.told() == ["down"]
    assert "refused 3 report batches of its for good" in (wire.got[0][1].detail or "")
    await _beat(db, agent, dead_letter_count=3)
    await platform.watch(60 * 25)
    await platform.watch(31)
    assert wire.told() == ["down", "up"]


async def test_a_heartbeats_container_figures_are_what_is_judged(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    agent = platform.agent
    said = {"container_processes": 990, "container_process_limit": 1000}
    said |= {"container_memory_mb": 950, "container_memory_limit_mb": 1024}
    await _beat(db, agent, **said)
    await platform.watch()
    await platform.watch(6)
    detail = wire.got[0][1].detail or ""
    assert "990 of the 1,000 processes" in detail
    assert "950 of the 1,024 MiB" in detail


async def test_results_stamped_ahead_are_told(db: AsyncSession, wire: Wire) -> None:
    platform = await make_platform(
        db,
        future_refused_count=1,
        future_refused_since=minutes_ago(3),
        last_future_refusal_at=minutes_ago(3),
    )
    await platform_alert(db, MAIL)
    await platform.watch()
    assert "1 result were" not in (wire.got[0][1].detail or "")
    assert "stamped ahead of time" in (wire.got[0][1].detail or "")


async def test_a_backlog_that_drains_is_not_told_and_one_that_stays_is(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, stored_reports_count=400)
    await platform_alert(db, MAIL)
    for oldest in range(40):
        await platform.watch(
            1, stored_reports_count=400 - oldest, stored_reports_oldest_timestamp=oldest
        )
    assert wire.got == []
    for _ in range(4):
        await platform.watch(5)
    assert wire.told() == ["down"]
    assert "361 older batches" in (wire.got[0][1].detail or "")
    await platform.watch(1, stored_reports_count=0)
    await platform.watch(5)
    assert wire.told() == ["down", "up"]


# ── A provider that fails ────────────────────────────────────────────────────


async def _fail(db: AsyncSession, alert_id: Any, provider_id: Any, **over: Any) -> None:
    db.add(
        NotificationLog(
            **{
                "alert_id": alert_id,
                "notification_provider_id": provider_id,
                "status": NotificationStatus.FAILED,
                "attempts": 1,
                "error_message": "HTTP 401 Unauthorized",
                "sent_at": minutes_ago(30),
                "delivered_at": minutes_ago(30),
                **over,
            }
        )
    )
    await db.flush()


async def test_a_provider_that_fails_is_told_through_another_and_never_itself(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (mail, hook) = await platform_alert(db, MAIL, HOOK)
    for _ in range(2):
        await _fail(db, alert.id, hook.id)
    await platform.watch()
    assert [(at, said.subject) for at, said in wire.got] == [
        (
            MAIL,
            f"⚠️ PROBLEM: {HOOK} - Its last 2 sends failed: HTTP 401 Unauthorized",
        )
    ]
    # A test through it that works ends it once that has lasted, and both hear of it.
    hook.last_test_at, hook.last_test_error = utc_now(), None
    await platform.watch(1)
    assert len(wire.got) == 1
    await platform.watch(30)
    assert [at for at, said in wire.got if said.is_recovery] in (
        [MAIL, HOOK],
        [HOOK, MAIL],
    )
    await platform.watch(1)
    assert len(wire.got) == 3


async def test_an_only_provider_says_what_it_missed_once_it_works(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (mail,) = await platform_alert(db, MAIL)
    for _ in range(4):
        await _fail(db, alert.id, mail.id)
    await platform.watch()
    assert wire.tries == 0
    assert (await platform.problem()).opened_at is not None

    mail.last_test_at = utc_now()
    await platform.watch(1)
    await platform.watch(30)
    ((_, said),) = wire.got
    assert said.is_recovery
    assert "Its last 4 sends failed" in (said.detail or "")


async def test_a_provider_that_fails_on_and_off_is_one_problem(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    start = platform.now
    for minute in range(0, 120, 10):
        at = start + timedelta(minutes=minute)
        if minute % 20:
            hook.last_test_at = at
        else:
            await _fail(db, alert.id, hook.id, sent_at=at, delivered_at=at)
        await platform.watch(10)
    assert wire.told() == ["down"]


async def test_the_end_is_told_when_the_start_reached_nobody(
    db: AsyncSession, wire: Wire
) -> None:
    """Both providers were down: the one told of the other could not be reached."""
    platform = await make_platform(db)
    alert, (mail, hook) = await platform_alert(db, MAIL, HOOK)
    await _fail(db, alert.id, hook.id)
    wire.dead = {MAIL}
    await platform.watch()
    (start,) = await db.scalars(
        select(NotificationLog).where(NotificationLog.platform_problem_id.is_not(None))
    )
    start.status, start.next_attempt_at = NotificationStatus.FAILED, None
    start.delivered_at = utc_now()

    wire.dead = set()
    mail.last_test_at = hook.last_test_at = utc_now()
    await platform.watch(1)
    await platform.watch(30)
    assert sorted(at for at, said in wire.got if said.is_recovery) == [HOOK, MAIL]


async def test_an_alert_made_later_tells_no_old_end(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (mail,) = await platform_alert(db, MAIL)
    alert.is_enabled = False
    await _fail(db, alert.id, mail.id)
    await platform.watch()
    mail.last_test_at = utc_now()
    await platform.watch(1)
    await platform.watch(30)
    assert (await platform.problem()).ended_at is not None
    alert.is_enabled = True
    await platform.watch(30)
    assert wire.got == []


@pytest.mark.parametrize(
    ("row", "failing"),
    [
        ({}, True),
        ({"status": NotificationStatus.RETRYING, "attempts": 3}, True),
        ({"status": NotificationStatus.RETRYING, "attempts": 2}, False),
        # Received by some of its recipients, or by nobody for a reason of its own.
        ({"reached": True}, False),
        ({"attempts": 0, "error_message": "Unreadable payload"}, False),
        ({"status": NotificationStatus.SUPPRESSED}, False),
        ({"status": NotificationStatus.RATE_LIMITED}, False),
    ],
)
async def test_what_counts_as_a_provider_that_fails(
    db: AsyncSession, row: dict[str, Any], failing: bool
) -> None:
    alert, (mail,) = await platform_alert(db, MAIL)
    await _fail(db, alert.id, mail.id, **row)
    assert (await PlatformHealthCoreService.sends_of(db, mail)).failing is failing


async def test_one_received_in_part_is_no_failure_whatever_ended_since(
    db: AsyncSession,
) -> None:
    """Of two some recipients were refused, the one decided first ended last."""
    alert, (mail,) = await platform_alert(db, MAIL)
    for decided, ended in ((30, 5), (20, 15)):
        await _fail(
            db,
            alert.id,
            mail.id,
            reached=True,
            sent_at=minutes_ago(decided),
            delivered_at=minutes_ago(ended),
        )
    assert not (await PlatformHealthCoreService.sends_of(db, mail)).failing


async def test_one_that_arrived_since_clears_the_failures(db: AsyncSession) -> None:
    alert, (mail,) = await platform_alert(db, MAIL)
    await _fail(db, alert.id, mail.id)
    await _fail(
        db,
        alert.id,
        mail.id,
        status=NotificationStatus.SENT,
        sent_at=minutes_ago(5),
        delivered_at=minutes_ago(5),
    )
    sends = await PlatformHealthCoreService.sends_of(db, mail)
    assert (sends.failing, sends.last_received_at is not None) == (False, True)


async def test_a_platform_alert_through_a_dead_provider_floods_nobody(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both providers refuse everything for an hour, for good: each problem, the
    providers' own among them, is told once through each other, not at every pass."""
    refusal = httpx.HTTPStatusError(
        "no",
        request=httpx.Request("POST", "https://a.example.test"),
        response=httpx.Response(401),
    )
    monkeypatch.setattr(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send",
        AsyncMock(side_effect=refusal),
    )
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL, HOOK)
    for _ in range(60):
        await platform.watch(1, container_processes=950)
    rows = (await db.scalars(select(NotificationLog))).all()
    assert {row.status for row in rows} == {NotificationStatus.FAILED}
    assert len(rows) == 4
    assert len(await platform.problems()) == 3


# ── The server's own work ────────────────────────────────────────────────────


def _job(**over: Any) -> JobConfiguration:
    return JobConfiguration(
        **{
            "job_key": "cleanup",
            "function_name": "cleanup",
            "display_name": "Cleanup",
            "category": SchedulerJobCategory.CLEANUP,
            "trigger_type": SchedulerTriggerType.INTERVAL,
            "interval_seconds": 60,
            "enabled": True,
            "retry_limit": 3,
            "retry_count": 0,
            "last_status": SchedulerExecutionStatus.SUCCESS,
            "next_run_at": utc_now() + timedelta(days=1),
            **over,
        }
    )


_FAILED = SchedulerExecutionStatus.FAILED


@pytest.mark.parametrize(
    ("over", "said"),
    [
        ({"last_status": _FAILED, "retry_count": 2}, None),
        (
            {"last_status": _FAILED, "retry_count": 3, "retry_limit": 0},
            "Failed 3 times in a row",
        ),
        (
            {"last_status": _FAILED, "retry_count": 4, "enabled": False},
            "Switched off after it failed 4 times in a row",
        ),
        # Switched off by a person.
        ({"enabled": False}, None),
        ({"enabled": False, "last_status": _FAILED, "retry_count": 1}, None),
    ],
)
async def test_which_jobs_are_told_of(
    db: AsyncSession, wire: Wire, over: dict[str, Any], said: str | None
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    db.add(_job(**over))
    await platform.watch()
    assert [context.detail for _, context in wire.got] == ([said] if said else [])


async def test_a_job_that_fails_on_and_off_is_one_problem_and_its_end_is_told(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    job = _job(retry_limit=0)
    db.add(job)
    for minute in range(60):
        failed = minute % 4
        job.retry_count = failed
        job.last_status = _FAILED if failed else SchedulerExecutionStatus.SUCCESS
        await platform.watch(1)
    assert wire.told() == ["down"]
    job.retry_count, job.last_status = 0, SchedulerExecutionStatus.SUCCESS
    # The page says so at once; who was told hears of it once it has lasted.
    assert await AlertingHealthCoreService.problems(db, platform.now) == []
    await platform.watch(1)
    await platform.watch(30)
    assert wire.told() == ["down", "up"]


async def test_a_job_the_scheduler_never_comes_to_is_told_after_a_while(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    db.add(_job(next_run_at=minutes_ago(60 * 24)))
    # As after a night with the server off: it has a while to come to it.
    await platform.watch()
    assert wire.got == []
    await platform.watch(11)
    assert wire.got[0][1].detail == "Did not run when it was due"


async def test_results_nobody_judges_are_told_and_a_busy_queue_is_not(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    check = make_check(agent_id=platform.agent.id)
    db.add(check)
    await db.flush()
    kind = PlatformProblemKind.ALERTING_STUCK

    async def oldest(minutes: float) -> None:
        for row in await db.scalars(select(AlertDecisionQueue)):
            await db.delete(row)
        await db.flush()
        db.add(
            AlertDecisionQueue(check_id=check.id, result_timestamp=minutes_ago(minutes))
        )
        await db.flush()

    async def stuck() -> bool:
        """Read without the worker, which `watch` runs."""
        found = await PlatformHealthCoreService.findings(db, platform.now)
        return any(finding.kind == kind for finding in found)

    # An agent whose clock is an hour slow: old by its stamp, and taken at once.
    await oldest(60)
    first = await PlatformProblemCRUD.oldest_undecided(db)
    await oldest(59)
    second = await PlatformProblemCRUD.oldest_undecided(db)
    assert first is not None
    assert second is not None
    assert first.key != second.key
    assert await stuck()

    for passed, opened in ((0, 0), (5, 0), (11, 1)):
        counts = await PlatformWatchCoreService.observe(
            db, platform.now + timedelta(minutes=passed)
        )
        assert counts.opened == opened, passed
    await oldest(1)
    moved = await PlatformWatchCoreService.observe(
        db, platform.now + timedelta(minutes=12)
    )
    assert moved.ended == 0
    ended = await PlatformWatchCoreService.observe(
        db, platform.now + timedelta(minutes=13)
    )
    assert ended.going_on == 1


async def test_a_loop_that_ends_no_pass_is_a_problem_and_one_not_started_is_not(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await PlatformHealthCoreService.stuck(db, utc_now()) == []
    pass_beats.beat(pass_beats.DECISIONS)
    assert await PlatformHealthCoreService.stuck(db, utc_now()) == []
    began = pass_beats.monotonic()
    monkeypatch.setattr(pass_beats, "monotonic", lambda: began + 700)
    (found,) = await PlatformHealthCoreService.stuck(db, utc_now())
    assert found.subject_name == "Alert decisions"


async def test_a_notification_due_long_ago_is_stuck_and_one_behind_another_is_not(
    db: AsyncSession,
) -> None:
    alert, (mail,) = await platform_alert(db, MAIL)
    for due in (minutes_ago(-5), minutes_ago(40)):
        await _fail(
            db,
            alert.id,
            mail.id,
            status=NotificationStatus.RETRYING,
            next_attempt_at=due,
        )
    # The second waits for the first, whose next try is still to come.
    by = timedelta(minutes=10)
    assert await PlatformProblemCRUD.longest_due(db, utc_now(), by) is None
    first = (
        await db.scalars(select(NotificationLog).order_by(NotificationLog.decision_seq))
    ).first()
    assert first is not None
    first.next_attempt_at = minutes_ago(30)
    await db.flush()
    longest = await PlatformProblemCRUD.longest_due(db, utc_now(), by)
    assert longest is not None
    assert longest.key == str(first.id)
