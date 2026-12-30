"""When a summary report is due: once for each of its days, through any clock change."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from app.core.report_schedule import ReportSchedule, hours_since
from app.models.enum_model import ReportFrequency, Weekday

pytestmark = pytest.mark.unit


def _weekly(**over: Any) -> ReportSchedule:
    return ReportSchedule(
        **{
            "frequency": ReportFrequency.WEEKLY,
            "weekday": Weekday.SUNDAY,
            "send_time": time(8),
            "time_zone": "Europe/London",
            **over,
        }
    )


def _monthly(day: int) -> ReportSchedule:
    return ReportSchedule(
        frequency=ReportFrequency.MONTHLY,
        month_day=day,
        send_time=time(8),
        time_zone="UTC",
    )


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _run(schedule: ReportSchedule, at: str, times: int) -> list[str]:
    moment, found = _at(at), []
    for _ in range(times):
        due_at = schedule.next_after(moment)
        assert due_at is not None
        found.append(due_at.strftime("%m-%d %H:%M"))
        moment = due_at
    return found


def test_a_week_is_kept_by_the_wall_clock() -> None:
    # The clocks go forward on 28 March 2027 and back on 31 October.
    assert _run(_weekly(), "2027-03-15T00:00", 3) == [
        "03-21 08:00",
        "03-28 07:00",
        "04-04 07:00",
    ]


@pytest.mark.parametrize(
    ("before", "due"),
    [
        # 01:30 is skipped that day: the report comes an hour later, once.
        ("2027-03-27T12:00", ["03-28 01:30", "04-04 00:30"]),
        # 01:30 comes twice that day: the first one is the report's.
        ("2027-10-30T12:00", ["10-31 00:30", "11-07 01:30"]),
    ],
)
def test_the_hour_a_clock_change_skips_or_repeats_has_one_report(
    before: str, due: list[str]
) -> None:
    assert _run(_weekly(send_time=time(1, 30)), before, 2) == due


def test_a_shorter_month_has_its_report_on_its_last_day() -> None:
    assert _run(_monthly(31), "2027-01-01T00:00", 4) == [
        "01-31 08:00",
        "02-28 08:00",
        "03-31 08:00",
        "04-30 08:00",
    ]


def test_the_moment_itself_is_not_the_next_one() -> None:
    due_at = _weekly().next_after(_at("2027-01-01T00:00"))
    assert due_at is not None
    assert _weekly().next_after(due_at) == due_at + timedelta(days=7)
    assert _weekly().last_before(due_at) == due_at - timedelta(days=7)


def test_a_time_zone_nobody_knows_is_never_due() -> None:
    schedule = _weekly(time_zone="Mars/Olympus")
    assert schedule.next_after(_at("2027-01-01T00:00")) is None
    assert schedule.last_before(_at("2027-01-01T00:00")) is None


def test_a_report_looks_back_to_the_one_before() -> None:
    due_before = _at("2027-01-04T08:00")
    on_time = due_before + timedelta(days=7, seconds=40)
    assert hours_since(due_before, on_time) == 7 * 24
    assert hours_since(due_before, on_time + timedelta(hours=3)) == 7 * 24 + 3
    # Results are not kept for ever.
    assert hours_since(due_before, on_time + timedelta(days=400)) == 90 * 24
