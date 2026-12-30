"""A heartbeat on a schedule: its deadline is the schedule's next time and its grace,
whenever the job calls."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import ValidationException
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import UserRole
from app.models.heartbeat_model import Heartbeat
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core import check_core_service, heartbeat_core_service
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from fixtures.heartbeats import DAY, HOUR, job_call, make_heartbeat, minute_pass
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

NIGHTLY = {"type": "cron", "lines": ["0 2 * * *"]}
Clock = Callable[[str], datetime]


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Sets the server's time."""

    def set_to(text: str) -> datetime:
        now = _at(text)
        for module in (heartbeat_core_service, check_core_service):
            monkeypatch.setattr(module, "utc_now", lambda: now)
        return now

    return set_to


async def _scheduled(db: AsyncSession, **over: Any) -> tuple[UUID, str]:
    return await make_heartbeat(
        db, **{"period_seconds": None, "schedule": NIGHTLY, **over}
    )


async def _due(db: AsyncSession, check_id: UUID) -> datetime:
    beat = await db.get(Heartbeat, check_id, populate_existing=True)
    assert beat is not None
    return beat.due_at


async def _errors(db: AsyncSession, check_id: UUID) -> list[str | None]:
    rows = await db.scalars(
        select(CheckResult.error)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.timestamp)
    )
    return list(rows)


async def test_a_call_off_schedule_never_moves_the_deadline(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 01:00")
    check_id, token = await _scheduled(db)
    assert await _due(db, check_id) == _at("2026-12-30 03:00")

    for called, due in (
        # Before its time: the night's run is still to come.
        ("2026-12-30 01:30", "2026-12-30 03:00"),
        ("2026-12-30 02:04", "2026-12-31 03:00"),
        # By hand at noon.
        ("2026-12-30 12:00", "2026-12-31 03:00"),
    ):
        clock(called)
        assert await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
        assert await _due(db, check_id) == _at(due)


async def test_a_job_whose_clock_is_a_moment_ahead_has_called(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 01:00")
    check_id, token = await _scheduled(db)
    clock("2026-12-30 01:59:58")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    assert await _due(db, check_id) == _at("2026-12-31 03:00")


async def test_a_missed_night_says_when_the_run_was_expected(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 01:00")
    check_id, token = await _scheduled(
        db, schedule=NIGHTLY | {"time_zone": "Asia/Kolkata"}
    )
    clock("2026-12-30 12:00")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))

    assert await minute_pass(db, _at("2026-12-30 21:29")) == []
    assert await minute_pass(db, _at("2026-12-30 21:31")) == [check_id]
    assert (await _errors(db, check_id))[-1] == (
        "No call for 9 h, expected at 2026-12-31 02:00 Asia/Kolkata"
    )
    # Once a night while it lasts, each after its own grace.
    assert await _due(db, check_id) == _at("2026-12-31 21:30")


async def test_each_time_is_missed_once_however_long_the_grace(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 12:01")
    check_id, _ = await _scheduled(
        db, schedule={"type": "on_calendar", "lines": ["*:0/5"]}
    )
    assert await _due(db, check_id) == _at("2026-12-30 13:05")
    assert await minute_pass(db, _at("2026-12-30 13:06")) == [check_id]
    assert await _due(db, check_id) == _at("2026-12-30 13:10")


async def test_a_nightly_job_is_waited_for_by_its_own_clock_through_a_change(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2027-10-30 01:05")
    check_id, token = await _scheduled(
        db, schedule=NIGHTLY | {"time_zone": "Europe/London"}
    )
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    # 02:00 in London is 25 hours after the 02:00 before it.
    assert await _due(db, check_id) == _at("2027-10-31 03:00")


@pytest.mark.parametrize("bulk", [True, False])
async def test_one_enabled_again_is_waited_for_from_its_next_time(
    db: AsyncSession, clock: Clock, bulk: bool
) -> None:
    clock("2026-12-30 01:00")
    check_id, _ = await _scheduled(db, enabled=False)
    clock("2027-01-05 12:00")
    if bulk:
        await CheckCoreService.bulk_set_enabled(
            db, [check_id], enabled=True, actor_is_admin=False
        )
    else:
        await HeartbeatCoreService.update(db, check_id, HeartbeatUpdate(enabled=True))
    assert await _due(db, check_id) == _at("2027-01-06 03:00")


async def _patched(db: AsyncSession, check_id: UUID, **changes: Any) -> Check:
    await HeartbeatCoreService.update(
        db, check_id, HeartbeatUpdate.model_validate(changes)
    )
    check = await db.get(Check, check_id, populate_existing=True)
    assert check is not None
    return check


async def test_a_change_of_schedule_is_waited_for_from_now(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 01:00")
    check_id, token = await _scheduled(db)
    clock("2026-12-30 02:05")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))

    clock("2026-12-30 10:00")
    # A new time that has passed today is tomorrow's.
    await _patched(db, check_id, schedule={"type": "cron", "lines": ["0 9 * * *"]})
    assert await _due(db, check_id) == _at("2026-12-31 10:00")
    # The same one again changes nothing.
    clock("2026-12-31 09:30")
    await _patched(db, check_id, schedule={"type": "cron", "lines": ["0 9 * * *"]})
    assert await _due(db, check_id) == _at("2026-12-31 10:00")
    # A longer grace keeps the run that is waited for.
    clock("2026-12-31 08:30")
    await _patched(db, check_id, grace_seconds=2 * HOUR)
    assert await _due(db, check_id) == _at("2026-12-31 11:00")
    # So does a shorter one, once that run is overdue by it: when a call was due is
    # always its deadline less the grace.
    clock("2026-12-31 09:30")
    await _patched(db, check_id, grace_seconds=600)
    assert await _due(db, check_id) == _at("2026-12-31 09:10")


async def test_a_period_ends_a_schedule_and_a_schedule_a_period(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 12:00")
    check_id, _ = await make_heartbeat(db)

    check = await _patched(
        db, check_id, schedule={"type": "on_calendar", "lines": ["Mon..Fri 02:00"]}
    )
    # What an earlier release waits for: a weekend is the longest it is apart.
    assert check.interval_seconds == 3 * DAY
    assert await _due(db, check_id) == _at("2026-12-31 03:00")

    check = await _patched(db, check_id, period_seconds=HOUR)
    assert check.interval_seconds == HOUR
    beat = await HeartbeatCRUD.get(db, check_id)
    assert beat is not None and beat.schedule is None
    assert await _due(db, check_id) == _at("2026-12-30 14:00")


async def test_one_that_never_comes_again_is_not_saved(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 12:00")
    over = {"type": "on_calendar", "lines": ["2026-12-30 11:00"]}
    with pytest.raises(ValidationException, match="never comes again"):
        await _scheduled(db, schedule=over)
    check_id, _ = await _scheduled(db)
    with pytest.raises(ValidationException, match="never comes again"):
        await _patched(db, check_id, schedule=over)


async def test_a_schedule_that_has_run_out_misses_nothing_more(
    db: AsyncSession, clock: Clock
) -> None:
    clock("2026-12-30 12:00")
    check_id, token = await _scheduled(
        db, schedule={"type": "on_calendar", "lines": ["2026-12-31 02:00"]}
    )
    clock("2026-12-31 02:01")
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    assert await _due(db, check_id) > _at("2999-01-01")
    # Its name can still be changed, the form sending the schedule it has.
    await _patched(
        db,
        check_id,
        display_name="done",
        schedule={"type": "on_calendar", "lines": ["2026-12-31 02:00"]},
    )


async def test_a_schedule_that_can_no_longer_be_read_is_still_watched(
    db: AsyncSession, clock: Clock
) -> None:
    """A time zone can go from a newer system's list."""
    now = clock("2026-12-30 12:00")
    check_id, token = await _scheduled(db)
    beat = await HeartbeatCRUD.get(db, check_id)
    assert beat is not None
    beat.schedule = NIGHTLY | {"time_zone": "Gone/Away"}
    await HeartbeatCRUD.save(db, beat)

    assert await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    assert await _due(db, check_id) == now + timedelta(seconds=DAY + HOUR)
    shown = await AdminHeartbeatCoreService.get_heartbeat(db, UserRole.EDITOR, check_id)
    assert shown.next_times == []
    missed = now + timedelta(seconds=DAY + HOUR + 60)
    assert await minute_pass(db, missed) == [check_id]
    assert (await _errors(db, check_id))[-1] == (
        "No call for 25 h, expected at 2026-12-31 12:00 UTC"
    )
