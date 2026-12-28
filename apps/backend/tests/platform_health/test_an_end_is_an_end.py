"""The end of a problem is told when it is over, and not when its figure stands still at
a cap, or what it is about was switched off or deleted."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core import pass_beats
from app.core.datetime_utils import utc_now
from app.models.enum_model import (
    AgentApprovalStatus,
    NotificationStatus,
    SchedulerExecutionStatus,
    SchedulerJobCategory,
    SchedulerTriggerType,
)
from app.models.notification_log_model import NotificationLog
from app.models.scheduler_model import JobConfiguration
from app.schemas.agent_schema import AgentHeartbeat
from app.services.core.agent_core_service import AgentCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.maintenance import close_window, open_window
from fixtures.platform import make_platform, minutes_ago, platform_alert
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


async def _beat(platform: Any, minutes: float, **said: Any) -> None:
    """The agent's heartbeat, and the pass `minutes` later."""
    agent = platform.agent
    await AgentCoreService.process_heartbeat(
        platform.db,
        agent.id,
        AgentHeartbeat.model_validate(
            {
                "agent_id": str(agent.id),
                "timestamp": utc_now().isoformat(),
                "status": "online",
                **said,
            }
        ),
        using_agent_key=True,
        verified_key_hash=agent.api_key_hash,
        verified_secret_hash=None,
    )
    await platform.watch(minutes)


async def test_an_agent_still_losing_all_is_not_said_to_be_over(
    db: AsyncSession, wire: Wire
) -> None:
    """The agent keeps at most 1,000 dead letters: at the cap the count stays, though
    each report is still refused for good, and only how many there ever were grows."""
    platform = await make_platform(db, dead_letter_count=1000, dead_letters_ever=1000)
    await platform_alert(db, MAIL)
    agent = platform.agent
    await _beat(platform, 0, dead_letter_count=1000, dead_letters_ever=1001)
    assert wire.told() == ["down"]
    agent.dead_letters_grew_at = minutes_ago(60 * 23)
    await db.flush()
    await _beat(platform, 0, dead_letter_count=1000, dead_letters_ever=1001)
    assert agent.dead_letters_grew_at < minutes_ago(60)
    await _beat(platform, 0, dead_letter_count=1000, dead_letters_ever=1061)
    assert agent.dead_letters_grew_at > minutes_ago(60)
    await platform.watch(60 * 2)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("at_cap", [False, True], ids=["control-stays", "at-the-cap"])
async def test_a_backlog_stuck_at_its_cap_is_not_said_to_be_over(
    db: AsyncSession, wire: Wire, at_cap: bool
) -> None:
    """At 10,000 stored batches the agent prunes the oldest for each new one: the
    oldest moves though nothing was sent."""
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    for _ in range(5):
        await platform.watch(
            5, stored_reports_count=10_000, stored_reports_oldest_timestamp=1
        )
    assert wire.told() == ["down"]
    for minute in range(20):
        await platform.watch(
            1, stored_reports_oldest_timestamp=(100 + minute) if at_cap else 1
        )
    assert wire.told() == ["down"]


@pytest.mark.parametrize("how", ["control", "disabled", "deleted"])
async def test_a_failing_provider_switched_off_is_not_said_to_work(
    db: AsyncSession, wire: Wire, how: str
) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    db.add(
        NotificationLog(
            alert_id=alert.id,
            notification_provider_id=hook.id,
            status=NotificationStatus.FAILED,
            attempts=1,
            error_message="HTTP 401 Unauthorized",
            sent_at=minutes_ago(30),
            delivered_at=minutes_ago(30),
        )
    )
    await platform.watch()
    if how == "disabled":
        hook.is_enabled = False
    elif how == "deleted":
        hook.soft_delete()
    await platform.watch(1)
    await platform.watch(31)
    assert "up" not in wire.told()


@pytest.mark.parametrize("how", ["control", "disabled", "deleted"])
async def test_an_agent_put_away_is_not_said_to_be_well(
    db: AsyncSession, wire: Wire, how: str
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    full = {"container_processes": 99, "container_process_limit": 100}
    await platform.watch(**full)
    await platform.watch(6)
    assert wire.told() == ["down"]
    if how == "disabled":
        platform.agent.approval_status = AgentApprovalStatus.DISABLED
        await db.flush()
    elif how == "deleted":
        await db.delete(platform.agent)
        await db.flush()
    heard = how == "control"
    await platform.watch(1, heard=heard)
    await platform.watch(11, heard=heard)
    assert wire.told() == ["down"]
    over = [problem.is_withdrawn for problem in await platform.problems()]
    assert over == [not heard]


@pytest.mark.parametrize("off", [False, True], ids=["control", "switched-off"])
async def test_a_failing_job_a_person_switches_off_is_not_said_to_be_over(
    db: AsyncSession, wire: Wire, off: bool
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    job = JobConfiguration(
        job_key="cleanup",
        function_name="cleanup",
        display_name="Cleanup",
        category=SchedulerJobCategory.CLEANUP,
        trigger_type=SchedulerTriggerType.INTERVAL,
        interval_seconds=60,
        enabled=True,
        retry_limit=0,
        retry_count=5,
        last_status=SchedulerExecutionStatus.FAILED,
        next_run_at=utc_now() + timedelta(days=1),
    )
    db.add(job)
    await platform.watch()
    if off:
        job.enabled = False
    await platform.watch(1)
    await platform.watch(31)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("window", [False, True], ids=["control", "after-a-window"])
async def test_a_closed_window_is_not_named_as_holding_a_problem(
    db: AsyncSession, wire: Wire, window: bool
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    full = {"container_processes": 99, "container_process_limit": 100}
    opened = await open_window(db, agents=[platform.agent.id]) if window else None
    await platform.watch(**full)
    await platform.watch(6)
    if opened is not None:
        await close_window(db, opened)
        await platform.watch(1)
        await platform.watch(1)
    assert wire.told() == ["down"]
    assert (await platform.problem()).held_by is None
