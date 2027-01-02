"""What a heartbeat is held to where its parts meet: a schedule with runs that are timed,
a check above it, a group whose key makes it, and a form that draws all of it."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core import heartbeat_words, rate_limit, server_start
from app.core.display_settings import DisplaySettings
from app.core.heartbeat_call import HeartbeatCall
from app.core.missed_call import missed_call_due
from app.crud.check_result_crud import CheckResultCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import HeartbeatCallKind, HeartbeatScheduleType, UserRole
from app.models.heartbeat_group_model import HeartbeatGroup
from app.models.heartbeat_model import Heartbeat
from app.services.core import (
    admin_heartbeat_core_service,
    heartbeat_core_service,
)
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService
from app.services.core.agent_assignment_core_service import (
    AgentAssignmentCoreService,
)
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from fixtures.factories import make_agent, make_check
from fixtures.heartbeat_groups import make_group, read_group, the_jobs_machine
from fixtures.heartbeats import HOUR, make_heartbeat, minute_pass
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

START, SUCCESS = HeartbeatCallKind.START, HeartbeatCallKind.SUCCESS
NIGHTLY = {"type": "cron", "lines": ["0 2 * * *"], "time_zone": "UTC"}
Clock = Callable[[str], datetime]


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture(autouse=True)
def long_up(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(server_start, "STARTED_AT", _at("2026-11-01 00:00"))
    monkeypatch.setattr(
        heartbeat_words,
        "current_display_settings",
        lambda: DisplaySettings(timezone="UTC", time_format="24h"),
    )
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Sets the server's time."""

    def set_to(text: str) -> datetime:
        now = _at(text)
        for module in (heartbeat_core_service, admin_heartbeat_core_service):
            monkeypatch.setattr(module, "utc_now", lambda: now)
        return now

    return set_to


async def _call(db: AsyncSession, token: str, kind: HeartbeatCallKind) -> None:
    assert await HeartbeatCoreService.record_call(db, token, HeartbeatCall(kind=kind))


async def _nightly(db: AsyncSession, **over: Any) -> tuple[UUID, str]:
    return await make_heartbeat(
        db, **{"period_seconds": None, "schedule": NIGHTLY, **over}
    )


async def _last(db: AsyncSession, check_id: UUID) -> CheckResult:
    result = await db.scalar(
        select(CheckResult)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.timestamp.desc())
        .limit(1)
    )
    assert result is not None
    return result


async def _late(db: AsyncSession, check_id: UUID, now: datetime) -> tuple[bool, bool]:
    """Whether it is late, as the pages' query reads it and as the API serves it."""
    current = await CheckResultCRUD.get_current_results_batch(
        db,
        [check_id],
        placement=await AgentAssignmentCoreService.placement(db, [check_id]),
        at=now,
    )
    served = await AdminHeartbeatCoreService.get_heartbeat(
        db, UserRole.EDITOR, check_id
    )
    return current[check_id].late, served.late


async def test_a_scheduled_job_is_late_until_it_starts_and_not_while_it_runs(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-29 02:30")
    check_id, token = await _nightly(db)
    await _call(db, token, SUCCESS)

    assert await _late(db, check_id, clock("2026-12-30 01:59")) == (False, False)
    assert await _late(db, check_id, clock("2026-12-30 02:05")) == (True, True)
    await _call(db, token, START)
    assert await _late(db, check_id, clock("2026-12-30 02:40")) == (False, False)
    await _call(db, token, SUCCESS)
    # A start before the last end is no run going on.
    assert await _late(db, check_id, clock("2026-12-31 02:05")) == (True, True)


async def test_a_job_that_never_started_is_told_apart_from_one_that_hangs(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-29 02:00")
    check_id, token = await _nightly(db)
    await _call(db, token, START)
    clock("2026-12-29 02:30")
    await _call(db, token, SUCCESS)

    assert await minute_pass(db, _at("2026-12-30 03:01")) == [check_id]
    never = await _last(db, check_id)
    assert never.error == (
        "The job never started: no call for 24 h, expected at 2026-12-30 02:00 UTC"
    )
    assert missed_call_due(json.loads(never.metrics or "{}")) == _at("2026-12-30 02:00")

    clock("2026-12-31 02:00")
    await _call(db, token, START)
    assert await minute_pass(db, _at("2026-12-31 03:01")) == [check_id]
    hangs = await _last(db, check_id)
    assert hangs.error == "The job started at 02:00 UTC and has not finished"
    # No check above holds it: the job's host let it begin.
    assert missed_call_due(json.loads(hangs.metrics or "{}")) is None


async def test_a_run_past_its_limit_leaves_the_schedules_next_time_to_come(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-29 01:00")
    check_id, token = await _nightly(db, max_run_seconds=3 * HOUR)
    clock("2026-12-29 02:00")
    await _call(db, token, START)
    # Its call is overdue at 03:00, and is waited for: the run may take until 05:00.
    assert await minute_pass(db, _at("2026-12-29 03:01")) == []

    run = await heartbeat_core_service.HeartbeatActivityCRUD.newest_going_on(
        db, [check_id]
    )
    over = _at("2026-12-29 05:01")
    assert await HeartbeatCoreService.record_overrun(
        db, run[check_id].id, check_id, over
    )

    assert (await _last(db, check_id)).error == (
        "The job started at 02:00 UTC and has not finished, over its limit of 3 h"
    )
    beat = await db.get(Heartbeat, check_id, populate_existing=True)
    assert beat is not None and beat.due_at == _at("2026-12-30 03:00")
    assert await minute_pass(db, over + timedelta(minutes=1)) == []


async def _host(db: AsyncSession) -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    host = make_check(agent_id=agent.id, display_name="host")
    db.add(host)
    await db.flush()
    return host


EVERYTHING: dict[str, Any] = {
    "period_seconds": None,
    "schedule": NIGHTLY,
    "grace_seconds": 2 * HOUR,
    "tags": ["backup"],
    "max_run_seconds": 3 * HOUR,
    "tell_unusual_runs": True,
    "must_contain": ["done"],
    "must_not_contain": ["ERROR", "Traceback"],
}


async def test_what_a_heartbeat_hands_out_makes_the_same_one_again(
    db: AsyncSession,
) -> None:
    host = await _host(db)
    check_id, _ = await make_heartbeat(
        db, **EVERYTHING, depends_on_check_id=host.id, description="Every night"
    )
    out = await AdminHeartbeatCoreService.export_heartbeat(
        db, UserRole.EDITOR, check_id
    )

    settings = out.model_dump(mode="json")
    again, _ = await make_heartbeat(db, **{**settings, "display_name": "second"})
    second = await AdminHeartbeatCoreService.export_heartbeat(
        db, UserRole.EDITOR, again
    )
    assert second.model_dump(mode="json") == {**settings, "display_name": "second"}
    assert {name: settings[name] for name in EVERYTHING} == EVERYTHING
    assert settings["depends_on_check_id"] == str(host.id)


async def test_a_group_gives_each_heartbeat_every_setting(db: AsyncSession) -> None:
    host = await _host(db)
    group_id, path = await make_group(
        db, defaults={**EVERYTHING, "depends_on_check_id": str(host.id)}
    )
    async with the_jobs_machine() as job:
        made = await job.post(f"{path}/web07?create=1", content=b"done")
    assert made.status_code == 200, made.text

    (one,) = (await read_group(db, group_id)).heartbeats
    out = await AdminHeartbeatCoreService.export_heartbeat(
        db, UserRole.EDITOR, one.check_id
    )
    settings = out.model_dump(mode="json")
    assert {name: settings[name] for name in EVERYTHING} == EVERYTHING
    assert settings["depends_on_check_id"] == str(host.id)


CRON, CALENDAR = HeartbeatScheduleType.CRON, HeartbeatScheduleType.ON_CALENDAR


@pytest.mark.parametrize(
    ("said", "schedule", "period"),
    [
        ("", NIGHTLY, 86_400),
        # A machine elsewhere runs the same line by its own clock.
        (
            "&time_zone=Asia/Kolkata",
            {**NIGHTLY, "time_zone": "Asia/Kolkata"},
            86_400,
        ),
        ("&cron=0 4 * * *", {**NIGHTLY, "lines": ["0 4 * * *"]}, 86_400),
        (
            "&on_calendar=*:0/30&time_zone=Europe/London",
            {"type": CALENDAR, "lines": ["*:0/30"], "time_zone": "Europe/London"},
            1_800,
        ),
        ("&period_seconds=3600", None, 3_600),
    ],
)
async def test_the_first_call_may_say_when_its_job_runs(
    db: AsyncSession, said: str, schedule: dict[str, Any] | None, period: int
) -> None:
    _, path = await make_group(db, defaults={"schedule": NIGHTLY})
    async with the_jobs_machine() as job:
        made = await job.post(f"{path}/web07?create=1{said}")
    assert made.status_code == 200, made.text
    beat = await db.scalar(select(Heartbeat))
    check = await db.scalar(select(Check))
    assert beat is not None and check is not None
    assert (beat.schedule, check.interval_seconds) == (schedule, period)


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("cron=0 4 * * *&on_calendar=daily", "Say one of"),
        ("cron=0 4 * * *&period_seconds=3600", "Say one of"),
        ("cron=at night", "five fields"),
        ("on_calendar=2020-*-*", "never comes again"),
        ("cron=0 4 * * *&time_zone=Mars", "time zone"),
        ("time_zone=Europe/London", "needs a schedule"),
    ],
)
async def test_a_first_call_that_says_it_wrong_makes_nothing_and_is_told_why(
    db: AsyncSession, said: str, why: str
) -> None:
    group_id, path = await make_group(db)
    async with the_jobs_machine() as job:
        refused = await job.post(f"{path}/web07?create=1&{said}")
    assert refused.status_code == 422, refused.text
    assert why in refused.json()["message"]
    assert (await read_group(db, group_id)).heartbeats == []


FORM = {
    "name": "nightly backups",
    "max_heartbeats": "40",
    "runs": "on_calendar",
    "calendar_lines": "Mon..Fri 02:00\r\nSat 04:00\r\n",
    "time_zone": "Europe/London",
    "grace": "90",
    "grace_unit": "minutes",
    "max_run": "3",
    "max_run_unit": "hours",
    "tell_unusual_runs": "true",
    "must_contain": "done",
    "must_not_contain": "ERROR\r\nTraceback",
    "tags": "backup, lab",
}


async def test_a_groups_form_takes_and_draws_every_setting(db: AsyncSession) -> None:
    host = await _host(db)
    async with web_client_as(db, "editor") as client:
        made = await client.post(
            "/heartbeat-groups", data=FORM | {"depends_on_check_id": str(host.id)}
        )
        assert made.status_code == 200, made.text
        group = await db.scalar(select(HeartbeatGroup))
        assert group is not None
        stored = dict(group.defaults)
        form = await client.get(f"/heartbeat-groups/{group.id}/edit")

    assert stored == {
        "schedule": {
            "type": "on_calendar",
            "lines": ["Mon..Fri 02:00", "Sat 04:00"],
            "time_zone": "Europe/London",
        },
        "grace_seconds": 5_400,
        "max_run_seconds": 3 * HOUR,
        "tell_unusual_runs": True,
        "must_contain": ["done"],
        "must_not_contain": ["ERROR", "Traceback"],
        "tags": ["backup", "lab"],
        "depends_on_check_id": str(host.id),
        "enabled": True,
    }
    assert (
        "Mon..Fri 02:00; Sat 04:00 (Europe/London), up to 1 h 30 min late" in made.text
    )
    assert "One run may take 3 h." in made.text
    assert ">\nMon..Fri 02:00\nSat 04:00</textarea>" in form.text
    assert ">\nERROR\nTraceback</textarea>" in form.text
    assert f'value="{host.id}" selected' in form.text


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"calendar_lines": "2020-*-*"}, "never comes again"),
        ({"runs": "cron", "cron_line": "at night"}, "five fields"),
        ({"runs": "every"}, "how often"),
        ({"max_run_unit": "years"}, "hours or days"),
    ],
)
async def test_what_no_heartbeat_takes_no_group_does(
    db: AsyncSession, over: dict[str, str], why: str
) -> None:
    async with web_client_as(db, "editor") as client:
        refused = await client.post("/heartbeat-groups", data=FORM | over)
    assert refused.status_code == 422
    assert why in refused.text
    assert await db.scalar(select(HeartbeatGroup.id)) is None
