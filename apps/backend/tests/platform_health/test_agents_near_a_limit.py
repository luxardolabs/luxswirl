"""An agent near a limit of its container is told of before its checks fail, once, and
its end once; what an agent does every day is not told at all."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fixtures.alert_scene import Wire, open_wire
from fixtures.maintenance import close_window, open_window
from fixtures.platform import (
    age_words,
    make_platform,
    minutes_ago,
    platform_alert,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MAIL = "mail.example.test"


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def test_a_leak_is_told_hours_before_the_limit_and_its_end_once(
    db: AsyncSession, wire: Wire
) -> None:
    """The shape of the agent that ran out: 350 more processes an hour, of 4,096."""
    platform = await make_platform(db, container_process_limit=4096)
    await platform_alert(db, MAIL)
    told_at = None
    for minute in range(0, 121, 5):
        held = 60 + round(350 * minute / 60)
        await platform.watch(
            5 if minute else 0, container_processes=held, subprocess_count=held - 40
        )
        if wire.got and told_at is None:
            told_at = minute, held
    assert told_at is not None
    assert told_at[1] < 4096 / 5
    assert wire.told() == ["down"]
    (_, context) = wire.got[0]
    assert context.subject.startswith("⚠️ PROBLEM: Agent nas - Holds ")
    assert "far more than its checks need" in (context.detail or "")

    # The agent starts again: over once it has stayed well below for a while.
    for _ in range(4):
        await platform.watch(5, container_processes=50, subprocess_count=20)
    assert wire.told() == ["down", "up"]
    assert wire.got[1][1].subject == "✅ PROBLEM OVER: Agent nas"
    assert (wire.got[1][1].detail or "").startswith("Over after ")


@pytest.mark.parametrize(
    ("figures", "said"),
    [
        (
            {"container_processes": 820, "container_process_limit": 1024},
            "820 of the 1,024 processes its container may hold (80%)",
        ),
        (
            {"open_file_descriptors": 900, "fd_limit_soft": 1024},
            "900 of the 1,024 files it may have open (88%)",
        ),
        (
            {"container_memory_mb": 1900, "container_memory_limit_mb": 2048},
            "1,900 of the 2,048 MiB of memory its container may use (93%)",
        ),
        ({"subprocess_count": 301}, "301 processes of its own"),
    ],
)
async def test_each_limit_is_told_with_its_figures(
    db: AsyncSession, wire: Wire, figures: dict[str, Any], said: str
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    await platform.watch(**figures)
    assert wire.told() == []
    await platform.watch(5)
    (_, context) = wire.got[0]
    assert said in (context.detail or "")
    assert "None" not in context.headline


async def test_an_ordinary_agent_and_a_burst_are_not_told(
    db: AsyncSession, wire: Wire
) -> None:
    """Fifteen browsers at once, a new dashboard check among them, and a scan's
    minute near the limit."""
    platform = await make_platform(
        db, container_process_limit=1024, container_memory_limit_mb=2048
    )
    await platform_alert(db, MAIL)
    for held in (60, 170, 170, 850, 170, 60):
        await platform.watch(
            1,
            container_processes=held,
            subprocess_count=min(held, 110),
            container_memory_mb=1700,
        )
    assert wire.got == []
    assert await platform.problems() == []


async def test_one_near_its_limit_for_less_than_five_minutes_is_not_told(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    for _ in range(5):
        await platform.watch(1, container_processes=900)
    assert wire.got == []
    await platform.watch(1, container_processes=900)
    assert wire.told() == ["down"]


async def test_one_that_drops_far_below_for_a_moment_is_one_problem(
    db: AsyncSession, wire: Wire
) -> None:
    """Browsers that start and end: well below the line every few minutes, and never
    for ten."""
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    for minute in range(90):
        busy = minute < 10 or minute % 15 < 7
        await platform.watch(1, container_processes=900 if busy else 100)
    assert wire.told() == ["down"]


async def test_a_figure_that_hovers_at_the_line_is_one_problem(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    for _ in range(7):
        await platform.watch(1, container_processes=830)
    for minute in range(60):
        await platform.watch(1, container_processes=830 if minute % 3 else 760)
    assert wire.told() == ["down"]


async def test_an_agent_gone_silent_neither_begins_nor_ends_one(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    assert wire.told() == ["down"]
    for _ in range(5):
        await platform.watch(10, heard=False)
    assert wire.told() == ["down"]
    assert (await platform.problem()).ended_at is None


async def test_nobody_is_told_while_it_is_snoozed_and_then_they_are(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    # Long enough ago that the snooze is over by the delivery's own clock too.
    platform.now = minutes_ago(50)
    await platform.watch(container_processes=900)
    await platform.watch(6)
    problem = await platform.problem()
    problem.snoozed_until = platform.now + timedelta(minutes=30)
    await platform_alert(db, MAIL)
    counts = await platform.watch(10)
    assert (wire.got, counts.held) == ([], 1)
    await platform.watch(25)
    assert wire.told() == ["down"]


async def test_a_window_over_the_agent_holds_it_until_it_closes(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    window = await open_window(db, agents=[platform.agent.id])
    platform.now = minutes_ago(20)
    for _ in range(3):
        await platform.watch(6, container_processes=900)
    problem = await platform.problem()
    assert wire.got == []
    assert problem.opened_at is not None
    assert problem.held_by == "patch night"

    await close_window(db, window)
    platform.now = minutes_ago(0)
    await platform.watch()
    assert wire.told() == ["down"]


async def test_one_that_ends_inside_a_window_is_never_told(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    window = await open_window(db, agents=[platform.agent.id])
    platform.now = minutes_ago(50)
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    for _ in range(3):
        await platform.watch(6, container_processes=10)
    await close_window(db, window)
    platform.now = minutes_ago(0)
    await platform.watch()
    assert (await platform.problem()).ended_at is not None
    assert wire.got == []


async def test_the_end_of_one_told_before_a_window_waits_for_it(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(db, MAIL)
    platform.now = minutes_ago(50)
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    assert wire.told() == ["down"]
    window = await open_window(db, agents=[platform.agent.id], since=30)
    for _ in range(3):
        await platform.watch(6, container_processes=10)
    assert wire.told() == ["down"]
    await close_window(db, window)
    platform.now = minutes_ago(0)
    await platform.watch()
    assert wire.told() == ["down", "up"]


async def test_an_alert_tells_only_of_what_it_watches(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(
        db, MAIL, trigger_config={"conditions": ["job_failing", "agent_backlog"]}
    )
    for _ in range(2):
        await platform.watch(6, container_processes=900)
    assert (await platform.problem()).opened_at is not None
    assert wire.got == []


async def test_reminders_follow_the_alert_and_one_that_wants_no_end_gets_none(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db, container_process_limit=1000)
    await platform_alert(
        db, MAIL, resend_interval_minutes=60, max_resends=1, notify_on_recovery=False
    )
    await platform.watch(container_processes=900)
    await platform.watch(6)
    await platform.watch(1)
    assert wire.told() == ["down"]
    problem_id = (await platform.problem()).id
    await age_words(db, problem_id, minutes=61)
    await platform.watch(1)
    await age_words(db, problem_id, minutes=61)
    await platform.watch(1)
    assert wire.told() == ["down", "down"]
    for _ in range(3):
        await platform.watch(6, container_processes=10)
    assert wire.told() == ["down", "down"]
