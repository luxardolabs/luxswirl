"""A problem of LuxSwirl's own is told once and ends once, whatever a person does to the
agent, the provider or the job meanwhile."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core import pass_beats
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.crud.notification_provider_crud import NotificationProviderCRUD
from app.models.enum_model import (
    AgentApprovalStatus,
    NotificationStatus,
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
    UserRole,
)
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.models.scheduler_model import JobConfiguration
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.scheduler_core_service import SchedulerCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.maintenance import close_window, open_window
from fixtures.platform import age_words, make_platform, minutes_ago, platform_alert
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
MAIL, HOOK = "mail.example.test", "hook.example.test"
DAY = 60 * 24
FULL = {"container_processes": 99, "container_process_limit": 100}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def _no_loops() -> Iterator[None]:
    pass_beats.forget()
    yield
    pass_beats.forget()


async def _log(db: AsyncSession, alert: Any, provider: Any, **over: Any) -> None:
    db.add(
        NotificationLog(
            **{
                "alert_id": alert.id,
                "notification_provider_id": provider.id,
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


def _job(**over: Any) -> JobConfiguration:
    return JobConfiguration(
        **{
            "job_key": "cleanup",
            "function_name": "cleanup",
            "display_name": "Cleanup",
            "category": SchedulerJobCategory.CLEANUP,
            "trigger_type": SchedulerTriggerType.CRON,
            "cron_expression": "0 2 * * *",
            "enabled": True,
            "retry_limit": 0,
            "retry_count": 5,
            "last_status": SchedulerExecutionStatus.FAILED,
            "next_run_at": utc_now() + timedelta(days=1),
            **over,
        }
    )


@pytest.mark.parametrize("how", ["control", "reset", "off-and-on"])
async def test_a_failing_job_reset_and_not_run_is_not_said_to_be_over(
    db: AsyncSession, wire: Wire, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    db.add(_job())
    await platform.watch()
    assert wire.told() == ["down"]
    if how == "reset":
        await SchedulerCoreService().reset_job(db, "cleanup")
    elif how == "off-and-on":
        await SchedulerCoreService().set_job_enabled(db, "cleanup", False)
        await platform.watch(5)
        await SchedulerCoreService().set_job_enabled(db, "cleanup", True)
    await platform.watch(1)
    await platform.watch(31)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("off_for", [40, 5])
async def test_a_job_off_and_on_ends_once_when_it_works(
    db: AsyncSession, wire: Wire, off_for: int
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    job = _job()
    db.add(job)
    await platform.watch()
    job.enabled = False
    await platform.watch(1)
    await platform.watch(off_for)
    job.enabled = True
    await platform.watch(1)
    job.retry_count, job.last_status = 0, SchedulerExecutionStatus.SUCCESS
    for passed in (1, 31, 1, 60):
        await platform.watch(passed)
    assert wire.told()[-1] == "up"
    assert wire.told().count("up") == 1
    assert all(p.ended_at for p in await platform.problems())


@pytest.mark.parametrize("paused", [False, True], ids=["control", "paused-5-min"])
async def test_a_loss_is_told_once_though_the_agent_was_paused(
    db: AsyncSession, wire: Wire, paused: bool
) -> None:
    platform = await make_platform(
        db, dead_letter_count=1, dead_letters_grew_at=minutes_ago(5)
    )
    await platform_alert(db, MAIL)
    await platform.watch()
    if paused:
        platform.agent.approval_status = AgentApprovalStatus.PAUSED
    await platform.watch(5)
    platform.agent.approval_status = AgentApprovalStatus.ACTIVE
    await platform.watch(1)
    await platform.watch(1)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("away", [5, 60])
async def test_an_agent_archived_and_restored_near_its_limit(
    db: AsyncSession, wire: Wire, away: int
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    await platform.watch(**FULL)
    await platform.watch(6)
    platform.agent.approval_status = AgentApprovalStatus.ARCHIVED
    await platform.watch(1, heard=False)
    await platform.watch(away, heard=False)
    platform.agent.approval_status = AgentApprovalStatus.ACTIVE
    await platform.watch(1)
    await platform.watch(6)
    assert "up" not in wire.told()
    await platform.watch(1, container_processes=5)
    for passed in (11, 1, 60):
        await platform.watch(passed)
    assert wire.told().count("up") == 1
    assert all(p.ended_at for p in await platform.problems())


async def _mended_by_a_send(db: AsyncSession, provider: Any, at: Any) -> None:
    other = make_alert(is_global=False)
    db.add(other)
    await db.flush()
    await _log(
        db,
        other,
        provider,
        status=NotificationStatus.SENT,
        reached=True,
        error_message=None,
        sent_at=at,
        delivered_at=at,
    )


@pytest.mark.parametrize("told_first", [True, False], ids=["told", "not-yet-told"])
async def test_a_provider_mended_while_its_problem_is_snoozed(
    db: AsyncSession, wire: Wire, told_first: bool
) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    alert.is_enabled = told_first
    await _log(db, alert, hook)
    await platform.watch()
    problem = await platform.problem()
    problem.snoozed_until = platform.now + timedelta(hours=3)
    alert.is_enabled = True
    await platform.watch(1)
    await _mended_by_a_send(db, hook, platform.now)
    for passed in (1, 31, 60):
        await platform.watch(passed)
    # Its three hours are over, by the delivery's clock too.
    problem.snoozed_until = utc_now() - timedelta(minutes=1)
    for passed in (90, 1, 1):
        await platform.watch(passed)
    assert problem.ended_at is not None
    assert wire.told(MAIL) == (["down", "up"] if told_first else [])
    assert wire.told(HOOK) == (["up"] if told_first else [])


@pytest.mark.parametrize("snoozed", [False, True], ids=["control", "snoozed-2h"])
async def test_the_only_provider_says_that_it_works_again(
    db: AsyncSession, wire: Wire, snoozed: bool
) -> None:
    """The module: with no other provider, once it works again its end is told all the
    same; and one snoozed is told of once the snooze is over."""
    platform = await make_platform(db)
    alert, (only,) = await platform_alert(db, MAIL)
    # Long enough ago that the snooze is over by the delivery's own clock too.
    platform.now = minutes_ago(150)
    await _log(db, alert, only, sent_at=minutes_ago(200), delivered_at=minutes_ago(200))
    await platform.watch()
    problem = await platform.problem()
    if snoozed:
        problem.snoozed_until = platform.now + timedelta(hours=2)
    await platform.watch(1)
    await _mended_by_a_send(db, only, platform.now)
    for passed in (1, 31, 60):
        await platform.watch(passed)
    if snoozed:
        assert wire.told() == []
    for passed in (30, 1, 1):
        await platform.watch(passed)
    assert wire.told() == ["up"]


async def test_a_provider_edited_then_tested_ends_once(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    await _log(db, alert, hook)
    await platform.watch()
    hook.config = {"post_url": "https://new.example.test/hook"}
    for passed in (1, 31, 60):
        await platform.watch(passed)
    assert wire.told(MAIL) == ["down"]
    await NotificationProviderCRUD.note_test(db, hook.id, platform.now, None)
    db.expire_all()
    for passed in (1, 31, 1, 60):
        await platform.watch(passed)
    assert wire.told(MAIL) == ["down", "up"]
    assert all(p.ended_at for p in await platform.problems())


async def test_a_provider_deleted_and_made_again(db: AsyncSession, wire: Wire) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    await _log(db, alert, hook)
    await platform.watch()
    hook.soft_delete()
    again = make_notification_provider(
        friendly_name=HOOK, config={"post_url": f"https://{HOOK}/hook"}
    )
    db.add(again)
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=again.id
        )
    )
    for passed in (1, 31, 1, 60):
        await platform.watch(passed)
    assert wire.told() == ["down"]
    assert all(p.ended_at for p in await platform.problems())


async def test_a_problem_that_ends_in_a_window_is_told_over_once(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    await platform.watch(**FULL)
    await platform.watch(6)
    window = await open_window(db, agents=[platform.agent.id])
    await platform.watch(1, container_processes=5)
    await platform.watch(11)
    assert wire.told() == ["down"]
    await close_window(db, window)
    await platform.watch(1)
    await platform.watch(1)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("late", [False, True], ids=["control", "an-older-one-late"])
async def test_a_provider_that_delivered_after_it_failed_works(
    db: AsyncSession, late: bool
) -> None:
    """Decided 60 min ago, delivered by a retry 10 min ago; the failure was 20 min ago.
    A newer notification went through 30 min ago."""
    alert, provider = make_alert(is_global=True), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    ok = {
        "status": NotificationStatus.SENT,
        "reached": True,
        "error_message": None,
    }
    if late:
        at = minutes_ago(30)
        await _log(db, alert, provider, **ok, sent_at=at, delivered_at=at)
    at = minutes_ago(20)
    await _log(db, alert, provider, sent_at=at, delivered_at=at)
    await _log(
        db,
        alert,
        provider,
        **ok,
        sent_at=minutes_ago(60),
        delivered_at=minutes_ago(10),
    )
    sends = await PlatformHealthCoreService.sends_of(db, provider)
    assert not sends.failing


@pytest.mark.parametrize("on_status", [["error"], ["success"], ["degraded"]])
async def test_an_alert_that_tells_of_no_failure_is_not_counted_on(
    db: AsyncSession, on_status: list[str]
) -> None:
    """One stored before on_status had to hold `error` still loads, and tells of no
    outage: explain_alerts says so."""
    agent = make_agent()
    alert = make_alert(is_global=True, trigger_config={"on_status": on_status})
    provider = make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    db.add_all(
        [
            make_check(agent_id=agent.id),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    tells = on_status == ["error"]
    told = await PlatformHealthCoreService.an_outage_would_be_told(db)
    health = await AlertingHealthCoreService.read(db, UserRole.VIEWER)
    assert (told, health.uncovered_count) == (tells, 0 if tells else 1)


async def test_a_certificate_alert_covers_no_outage(db: AsyncSession) -> None:
    agent = make_agent()
    alert = make_alert(
        is_global=True, trigger_type="ssl_cert_expiry", trigger_config={}
    )
    provider = make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    db.add_all(
        [
            make_check(agent_id=agent.id),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    health = await AlertingHealthCoreService.read(db, UserRole.VIEWER)
    assert health.uncovered_count == 1
    assert not await PlatformHealthCoreService.an_outage_would_be_told(db)


@pytest.mark.parametrize("purged", [False, True], ids=["control", "purged"])
async def test_a_mended_provider_stays_mended_past_the_purge(
    db: AsyncSession, purged: bool
) -> None:
    """A check has been down for 100 days: its row failed at this provider, and is kept
    while the outage lasts. A certificate notice went through the provider 95 days ago."""
    platform = await make_platform(db)
    check = make_check(agent_id=platform.agent.id)
    down = make_alert(is_global=True)
    cert = make_alert(trigger_type="ssl_cert_expiry", trigger_config={})
    provider = make_notification_provider()
    db.add_all([check, down, cert, provider])
    await db.flush()
    at = minutes_ago(100 * DAY)
    await _log(
        db,
        down,
        provider,
        check_id=check.id,
        notification_hash="status:down",
        sent_at=at,
        delivered_at=at,
    )
    at = minutes_ago(95 * DAY)
    for state in ("ssl:7", "ssl:ok"):
        await _log(
            db,
            cert,
            provider,
            check_id=check.id,
            notification_hash=state,
            status=NotificationStatus.SENT,
            reached=True,
            error_message=None,
            sent_at=at,
            delivered_at=at,
        )
    provider_id = provider.id
    if purged:
        await NotificationLogCRUD.delete_older_than(db, minutes_ago(90 * DAY))
    db.expire_all()
    found = await db.get(NotificationProvider, provider_id)
    assert found is not None
    assert not (await PlatformHealthCoreService.sends_of(db, found)).failing


@pytest.mark.parametrize("purged", [False, True], ids=["control", "purged"])
@pytest.mark.parametrize("subject", ["job", "agent"])
async def test_an_end_a_snooze_holds_is_told_past_the_purge(
    db: AsyncSession, wire: Wire, subject: str, purged: bool
) -> None:
    """Told of 100 days ago and over while it is snoozed: the log is purged before the
    snooze is. The agent's other problem, over meanwhile, takes nothing of it."""
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    job = _job()
    if subject == "job":
        db.add(job)
    await platform.watch(**(FULL if subject == "agent" else {}))
    await platform.watch(6)
    assert wire.told() == ["down"]
    problem = await platform.problem()
    await age_words(db, problem.id, minutes=100 * DAY)
    problem.snoozed_until = platform.now + timedelta(days=3)
    if subject == "agent":
        await platform.watch(1, dead_letters_grew_at=platform.now, dead_letter_count=1)
        await platform.watch(DAY)
        await platform.watch(31)
        assert wire.told() == ["down", "down", "up"]
    job.retry_count, job.last_status = 0, SchedulerExecutionStatus.SUCCESS
    await platform.watch(1, container_processes=1)
    await platform.watch(31)
    assert problem.ended_at is not None
    assert problem.snoozed_until > platform.now
    told = wire.told()
    if purged:
        await NotificationLogCRUD.delete_older_than(db, minutes_ago(90 * DAY))
    problem.snoozed_until = minutes_ago(1)
    await platform.watch(1)
    await platform.watch(1)
    assert wire.told() == [*told, "up"]


async def test_a_provider_fixed_and_tested_while_off_starts_no_new_problem(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    await _log(db, alert, hook)
    await platform.watch()
    hook.is_enabled = False
    for passed in (1, 40):
        await platform.watch(passed)
    await NotificationProviderCRUD.note_test(db, hook.id, platform.now, None)
    db.expire_all()
    hook.is_enabled = True
    for passed in (1, 31, 31):
        await platform.watch(passed)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("late", [False, True], ids=["control", "attached-later"])
async def test_a_provider_attached_later_is_told_no_end_of_what_it_never_heard(
    db: AsyncSession, wire: Wire, late: bool
) -> None:
    """The alert's provider is taken off, the problem ends, and days later another is
    put on the alert."""
    platform = await make_platform(db)
    alert, (mail,) = await platform_alert(db, MAIL)
    await platform.watch(**FULL)
    await platform.watch(6)
    mail.soft_delete()
    await platform.watch(1, container_processes=5)
    await platform.watch(11)
    if late:
        await platform.watch(9 * DAY)
        other = make_notification_provider(config={"post_url": f"https://{HOOK}/h"})
        db.add(other)
        await db.flush()
        db.add(
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=other.id
            )
        )
    await platform.watch(1)
    assert wire.told(HOOK) == []


@pytest.mark.parametrize("kind", ["backlog", "limit"])
async def test_a_short_pause_tells_nothing_again(
    db: AsyncSession, wire: Wire, kind: str
) -> None:
    figures: dict[str, Any] = (
        FULL
        if kind == "limit"
        else {"stored_reports_count": 5, "stored_reports_oldest_timestamp": 1}
    )
    platform = await make_platform(db, **figures)
    await platform_alert(db, MAIL)
    for _ in range(5):
        await platform.watch(5)
    platform.agent.approval_status = AgentApprovalStatus.PAUSED
    await platform.watch(1)
    await platform.watch(3)
    platform.agent.approval_status = AgentApprovalStatus.ACTIVE
    for _ in range(5):
        await platform.watch(5)
    assert wire.told() == ["down"]
