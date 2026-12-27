"""When a maintenance window is open: across clock changes, midnight and an early end."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from app.core.maintenance_schedule import (
    WindowSchedule,
    last_to_close,
    read_time_zone,
)
from app.models.enum_model import Weekday

pytestmark = pytest.mark.unit

CHICAGO = "America/Chicago"


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _weekly(
    start: str, minutes: int, *days: Weekday, zone: str = CHICAGO
) -> WindowSchedule:
    return WindowSchedule(
        days=days,
        start_time=time.fromisoformat(start),
        duration=timedelta(minutes=minutes),
        time_zone=zone,
    )


@pytest.mark.parametrize(
    ("day", "opens", "closes"),
    [
        # Standard time, then the night the clocks go forward (02:00 is 03:00), then
        # summer time: always 22:00 on the wall, always eight hours.
        ("2027-03-06", "2027-03-07T04:00", "2027-03-07T12:00"),
        ("2027-03-13", "2027-03-14T04:00", "2027-03-14T12:00"),
        ("2027-03-20", "2027-03-21T03:00", "2027-03-21T11:00"),
        # And the night they go back.
        ("2027-11-06", "2027-11-07T03:00", "2027-11-07T11:00"),
        ("2027-11-13", "2027-11-14T04:00", "2027-11-14T12:00"),
    ],
)
def test_a_weekly_window_opens_by_the_wall_clock(
    day: str, opens: str, closes: str
) -> None:
    schedule = _weekly("22:00", 480, Weekday.SATURDAY)
    assert datetime.fromisoformat(day).weekday() == 5
    opening = schedule.open_at(_at(opens))
    assert opening is not None
    assert (opening.opens_at, opening.closes_at) == (_at(opens), _at(closes))
    before = _at(opens) - timedelta(seconds=1)
    assert schedule.open_at(before) is None
    assert schedule.open_at(_at(closes)) is None
    assert schedule.next_after(before) == opening


def test_a_start_in_the_hour_a_change_skips_opens_an_hour_later() -> None:
    schedule = _weekly("02:30", 60, Weekday.SUNDAY)
    opening = schedule.next_after(_at("2027-03-14T00:00"))
    assert opening is not None
    assert opening.opens_at == _at("2027-03-14T08:30")  # 03:30 summer time


def test_a_start_in_the_hour_a_change_repeats_opens_once() -> None:
    schedule = _weekly("01:30", 20, Weekday.SUNDAY)
    openings = schedule.openings(_at("2027-11-07T00:00"), _at("2027-11-08T00:00"))
    assert [opening.opens_at for opening in openings] == [_at("2027-11-07T06:30")]


def test_a_window_a_week_long_is_always_open() -> None:
    schedule = _weekly("00:00", 7 * 24 * 60, Weekday.MONDAY)
    start = _at("2027-01-04T06:00")
    assert all(
        schedule.open_at(start + timedelta(hours=hours)) for hours in range(24 * 21)
    )


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Pago_Pago"])
def test_days_are_those_of_the_windows_own_zone(zone: str) -> None:
    schedule = _weekly("23:30", 90, Weekday.WEDNESDAY, zone=zone)
    start = _at("2027-06-01T00:00")
    for hours in range(24 * 14):
        opening = schedule.next_after(start + timedelta(hours=hours))
        assert opening is not None
        local = opening.opens_at.astimezone(read_time_zone(zone))
        assert (local.weekday(), local.hour, local.minute) == (2, 23, 30)
        assert opening.opens_at - start - timedelta(hours=hours) <= timedelta(days=7)


def test_ending_one_opening_leaves_the_next() -> None:
    schedule = _weekly("22:00", 480, Weekday.FRIDAY, Weekday.SATURDAY)
    ended = _at("2027-06-12T04:00")
    cut = WindowSchedule(**{**vars(schedule), "ended_at": ended})
    before = cut.open_at(ended - timedelta(seconds=1))
    assert before is not None
    assert before.closes_at == ended
    assert cut.open_at(ended) is None
    following = cut.next_after(ended)
    assert following is not None
    assert following.opens_at == _at("2027-06-13T03:00")
    assert following.closes_at == _at("2027-06-13T11:00")


def test_a_one_off_window() -> None:
    schedule = WindowSchedule(
        starts_at=_at("2027-06-12T04:00"), ends_at=_at("2027-06-12T06:00")
    )
    opening = schedule.next_after(_at("2020-01-01T00:00"))
    assert opening is not None
    assert schedule.open_at(opening.opens_at) == opening
    assert schedule.open_at(opening.closes_at) is None
    assert schedule.next_after(opening.opens_at) is None


def test_the_last_to_close_is_named() -> None:
    first = WindowSchedule(starts_at=_at("2027-01-01"), ends_at=_at("2027-01-05"))
    second = WindowSchedule(starts_at=_at("2027-01-02"), ends_at=_at("2027-01-04"))
    at = _at("2027-01-03")
    open_now = [
        (opening, name)
        for name, schedule in (("second", second), ("first", first))
        if (opening := schedule.open_at(at))
    ]
    assert last_to_close(open_now) == "first"
    assert last_to_close([]) is None


@pytest.mark.parametrize(
    "name", ["Mars/Base", "../../etc/passwd", "/etc/localtime", "", "a\0b"]
)
def test_what_is_no_time_zone_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a time zone"):
        read_time_zone(name)
