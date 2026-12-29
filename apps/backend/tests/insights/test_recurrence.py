"""Which outages repeat on a schedule, and which only look as if they might."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from app.core.recurrence import Schedule, find_schedule

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
UTC_ZONE = ZoneInfo("UTC")
CHICAGO = ZoneInfo("America/Chicago")
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _chances(seed: object) -> Iterator[float]:
    """Numbers from 0 to 1 with no pattern, the same for the same seed."""
    place = 0
    while True:
        digest = hashlib.sha256(f"{seed}/{place}".encode()).digest()
        yield int.from_bytes(digest[:8], "big") / 2**64
        place += 1


def _find(
    starts: list[datetime],
    *,
    now: datetime = NOW,
    interval: timedelta = MIN,
    zones: tuple[ZoneInfo, ...] = (UTC_ZONE,),
) -> Schedule | None:
    return find_schedule(starts, now, interval=interval, zones=zones)


def _at(
    clock: str, days_ago: int, zone: ZoneInfo = UTC_ZONE, now: datetime = NOW
) -> datetime:
    """That time of the day, so many days before `now`'s, on the zone's clock."""
    hour, minute = map(int, clock.split(":"))
    day = now.astimezone(zone).date() - days_ago * DAY
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)


def _seen(starts: list[datetime], within: timedelta) -> list[datetime]:
    """Each as a check that runs once in `within` sees it: late by a part of that."""
    return [
        start + late * within for start, late in zip(starts, _chances(1), strict=False)
    ]


def test_every_twelve_hours_at_eleven_past() -> None:
    starts = [_at(clock, day) for day in range(1, 8) for clock in ("06:11", "18:11")]
    schedule = _find(_seen(starts, MIN))
    assert schedule is not None
    assert (schedule.period, schedule.times()) == (12 * HOUR, ["06:11", "18:11"])
    # This morning's did not come.
    assert (len(schedule.members), schedule.missed) == (14, 1)


@pytest.mark.parametrize(
    ("starts", "period", "times"),
    [
        ([_at("02:30", day) for day in range(1, 8)], DAY, ["02:30"]),
        # Two times of the day no even period holds.
        (
            [_at(clock, day) for day in range(1, 8) for clock in ("06:00", "14:30")],
            DAY,
            ["06:00", "14:30"],
        ),
        # A job of the working days: 19 and 20 December are a weekend.
        ([_at("09:05", day) for day in (0, 1, 2, 3, 4, 7)], DAY, ["09:05"]),
        ([_at("03:00", 7 * week + 5) for week in range(4)], 7 * DAY, ["Sunday 03:00"]),
        # Around midnight, on both sides of it.
        (
            [
                _at("00:01", 1),
                _at("23:59", 3),
                _at("00:02", 3),
                _at("23:58", 5),
                _at("00:00", 5),
            ],
            DAY,
            ["23:58"],
        ),
    ],
)
def test_a_schedule_by_the_clock(
    starts: list[datetime], period: timedelta, times: list[str]
) -> None:
    schedule = _find(starts)
    assert schedule is not None
    assert (schedule.period, schedule.times()) == (period, times)


def test_every_hour_twice() -> None:
    starts = [
        NOW - ago * HOUR + minute * MIN
        for ago in range(1, 20)
        for minute in (11.0, 41.0)
    ]
    schedule = _find(starts)
    assert schedule is not None
    assert schedule.period == HOUR
    assert schedule.times()[:3] == ["00:11", "00:41", "01:11"]


@pytest.mark.parametrize("hours", [5, 36])
def test_a_gap_no_clock_keeps(hours: int) -> None:
    starts = [NOW - hours * HOUR * back - 7 * MIN for back in range(1, 8)]
    schedule = _find(starts)
    assert schedule is not None
    assert (schedule.period, schedule.times()) == (hours * HOUR, [])
    assert schedule.zone is None


@pytest.mark.parametrize("day", [datetime(2026, 11, 4, 12, tzinfo=UTC), NOW])
def test_a_nightly_job_goes_on_through_the_change_of_the_clock(day: datetime) -> None:
    """The clocks of Chicago went back on 1 November 2026: its 02:30 is 07:30 UTC
    before it and 08:30 after."""
    starts = [_at("02:30", back, CHICAGO, day) for back in range(7)]
    schedule = _find(starts, now=day, zones=(CHICAGO, UTC_ZONE))
    assert schedule is not None
    assert (schedule.zone, schedule.times()) == (CHICAGO, ["02:30"])
    assert (len(schedule.members), schedule.missed) == (7, 0)


def test_a_job_kept_by_utc_is_told_in_utc_through_the_change() -> None:
    now = datetime(2026, 11, 4, 12, tzinfo=UTC)
    starts = [_at("07:30", back, UTC_ZONE, now) for back in range(1, 8)]
    schedule = _find(starts, now=now, zones=(CHICAGO, UTC_ZONE))
    assert schedule is not None
    assert (schedule.zone, schedule.times()) == (UTC_ZONE, ["07:30"])


def test_a_check_that_runs_every_five_minutes() -> None:
    starts = _seen([_at("02:30", day) for day in range(1, 8)], 5 * MIN)
    schedule = _find(starts, interval=5 * MIN)
    assert schedule is not None
    assert schedule.period == DAY


def test_other_outages_beside_the_schedule() -> None:
    nightly = [_at("02:30", day) for day in range(1, 8)]
    others = [NOW - 31 * HOUR, NOW - 77 * HOUR]
    schedule = _find([*others, *nightly])
    assert schedule is not None
    assert schedule.members == frozenset(range(2, 9))


def test_a_schedule_among_as_many_chance_outages_again() -> None:
    """Three others a day, at any time."""
    nightly = _seen([_at("02:30", day) for day in range(1, 8)], MIN)
    chance = _chances("others")
    others = [NOW - next(chance) * 7 * DAY for _ in range(21)]
    schedule = _find([*nightly, *others])
    assert schedule is not None
    assert (schedule.period, schedule.times()) == (DAY, ["02:30"])


@pytest.mark.parametrize(
    "starts",
    [
        [],
        [_at("02:30", 1)],
        # Two outages, a day apart to the minute, are chance; so are three.
        [_at("02:30", 1), _at("02:30", 2)],
        [_at("02:30", 1), _at("02:30", 2), _at("02:30", 3)],
        # Three Sundays at three: too regular for chance, and too few all the same.
        [_at("03:00", 7 * week + 5) for week in range(3)],
        # It stopped three days ago.
        [_at("02:30", day) for day in (4, 5, 6, 7)],
        # Four nights, at four times.
        [
            _at(clock, i + 1)
            for i, clock in enumerate(("02:30", "03:10", "01:20", "04:00"))
        ],
        # Failing every few minutes, however evenly.
        [NOW - 10 * MIN * back for back in range(1, 200)],
        # Four in a second: no gap to go by.
        [NOW - HOUR] * 4,
    ],
)
def test_no_schedule(starts: list[datetime]) -> None:
    assert _find(starts) is None


@pytest.mark.parametrize("a_day", [0.6, 1, 3, 10, 40, 150])
def test_chance_makes_no_schedule(a_day: float) -> None:
    """Checks that fail at any time, from every other day to every ten minutes."""
    found = []
    for check in range(100):
        chance = _chances((a_day, check))
        starts = sorted(NOW - next(chance) * 7 * DAY for _ in range(int(a_day * 7)))
        if (schedule := _find(starts)) is not None:
            found.append(schedule)
    assert found == []


def test_an_outage_stamped_ahead_of_now() -> None:
    """An agent's clock runs a little fast."""
    starts = [NOW + MIN - day * DAY for day in range(5)]
    schedule = _find(starts)
    assert schedule is not None
    assert (schedule.times(), schedule.missed) == (["12:01"], 0)


def _failing_runs(
    every: timedelta, share: float, days: int, seed: object
) -> list[datetime]:
    """When outages began of a check that runs so often and fails at that share of its
    runs, whichever they are."""
    chance = _chances((every, share, seed))
    at, up, starts = NOW - days * DAY + next(chance) * every, True, []
    while at < NOW:
        fails = next(chance) < share
        if fails and up:
            starts.append(at)
        up = not fails
        at += every
    return starts


@pytest.mark.parametrize("share", [0.01, 0.05, 0.1, 0.3, 0.6])
@pytest.mark.parametrize("minutes", [5, 10, 30, 120, 360])
def test_a_check_that_fails_at_any_of_its_runs_keeps_no_schedule(
    minutes: int, share: float
) -> None:
    """Its outages can only begin when it runs, so they fall on the same minutes of
    every hour, and that is no schedule."""
    every = minutes * MIN
    named = [
        schedule
        for seed in range(25)
        if (schedule := _find(_failing_runs(every, share, 7, seed), interval=every))
    ]
    assert named == []


@pytest.mark.parametrize("days", [7, 31])
@pytest.mark.parametrize(
    ("hours", "weekend"),
    [(range(1, 5), True), ((22, 23, *range(6)), True), (range(9, 17), False)],
    ids=["night", "long_night", "office_hours"],
)
def test_a_check_that_flaps_at_certain_hours_keeps_no_schedule(
    hours: Sequence[int], weekend: bool, days: int
) -> None:
    """One to eight outages in those hours of each day, at any of its runs."""
    named = []
    for seed in range(400 if days == 7 else 100):
        chance = _chances((*hours, days, seed))
        every = (1, 5, 15)[seed % 3] * MIN
        share = min(0.5, 2 ** (seed % 4) * every / (len(hours) * HOUR))
        at, up, starts = NOW - days * DAY + next(chance) * every, True, []
        while at < NOW:
            on = at.hour in hours and (weekend or at.weekday() < 5)
            fails = on and next(chance) < (share if up else 0.5)
            if fails and up:
                starts.append(at)
            up = not fails
            at += every
        if (schedule := _find(starts, interval=every)) is not None:
            named.append((seed, schedule.period, schedule.times()))
    assert named == []


@pytest.mark.parametrize("missed", [0, 1])
def test_a_nightly_job_beside_others_of_the_same_hours(missed: int) -> None:
    """Two more outages, within two hours of it, in the week."""
    nightly = _seen([_at("02:30", day) for day in range(1, 8 - missed)], MIN)
    others = [_at("01:20", 3), _at("03:55", 6)]
    schedule = _find([*nightly, *others])
    assert schedule is not None
    assert (schedule.period, schedule.times()) == (DAY, ["02:30"])


@pytest.mark.parametrize("asked", range(14))
def test_a_working_day_job_is_daily_whichever_day_it_is_asked_about(
    asked: int,
) -> None:
    now = NOW + asked * DAY
    starts = [
        start
        for back in range(1, 32)
        if (start := _at("09:05", back, now=now)).weekday() < 5
    ]
    # One of them did not come.
    del starts[3]
    schedule = _find(starts, now=now)
    assert schedule is not None
    assert (schedule.period, schedule.times()) == (DAY, ["09:05"])


def test_two_nights_of_a_week_missed() -> None:
    schedule = _find([_at("02:30", day) for day in (0, 1, 3, 4, 6)])
    assert schedule is not None
    assert (schedule.times(), schedule.missed) == (["02:30"], 2)


# When clocks were changed in 2026, on both sides of UTC, and by half an hour in one.
CLOCK_CHANGES = [
    ("Europe/Berlin", datetime(2026, 3, 29, 1, tzinfo=UTC)),
    ("Europe/Berlin", datetime(2026, 10, 25, 1, tzinfo=UTC)),
    ("America/Chicago", datetime(2026, 3, 8, 8, tzinfo=UTC)),
    ("America/Chicago", datetime(2026, 11, 1, 7, tzinfo=UTC)),
    ("Australia/Adelaide", datetime(2026, 4, 4, 16, 30, tzinfo=UTC)),
    ("Australia/Adelaide", datetime(2026, 10, 3, 16, 30, tzinfo=UTC)),
    ("Australia/Lord_Howe", datetime(2026, 4, 4, 15, tzinfo=UTC)),
    ("Australia/Lord_Howe", datetime(2026, 10, 3, 15, 30, tzinfo=UTC)),
]
SINCE_CHANGE = [-2, 1, 3, 5, 8, 15, 22, 29, 40]


def test_the_clocks_are_changed_when_these_tests_say() -> None:
    for name, change in CLOCK_CHANGES:
        before, after = (
            (change + side * MIN).astimezone(ZoneInfo(name)).utcoffset()
            for side in (-1, 1)
        )
        assert before != after, name


@pytest.mark.parametrize("since_change", SINCE_CHANGE)
@pytest.mark.parametrize("hours", [24, 12, 6])
@pytest.mark.parametrize(("name", "change"), CLOCK_CHANGES)
def test_a_job_on_utc_is_told_in_utc_for_weeks_after_a_clock_change(
    name: str, change: datetime, hours: int, since_change: int
) -> None:
    """With two outages beside it at other times."""
    now = change + since_change * DAY + 10 * HOUR
    first = datetime(2026, 1, 1, 2, 10, tzinfo=UTC)
    due = [first + turn * hours * HOUR for turn in range(365 * 24 // hours)]
    starts = [start for start in due if now - 31 * DAY < start < now]
    others = [now - 4 * DAY - 95 * MIN, now - 19 * DAY - 200 * MIN]
    for beside in ([], others):
        found = _find([*starts, *beside], now=now, zones=(ZoneInfo(name), UTC_ZONE))
        assert found is not None
        assert found.members == frozenset(range(len(starts))), found
        assert found.missed == 0
        if -2 < since_change < 31:
            assert (found.zone, found.period) == (UTC_ZONE, hours * HOUR)


@pytest.mark.parametrize("since_change", SINCE_CHANGE)
@pytest.mark.parametrize("clock", ["00:30", "05:30", "14:05"])
@pytest.mark.parametrize(("name", "change"), CLOCK_CHANGES)
def test_a_job_on_local_time_is_one_schedule_through_a_clock_change(
    name: str, change: datetime, clock: str, since_change: int
) -> None:
    zone = ZoneInfo(name)
    now = change + since_change * DAY + 10 * HOUR
    starts = [
        start for back in range(32) if (start := _at(clock, back, zone, now)) < now
    ]
    found = _find(starts, now=now, zones=(zone, UTC_ZONE))
    assert found is not None
    assert (found.zone, found.period, found.times()) == (zone, DAY, [clock])
    assert (len(found.members), found.missed) == (len(starts), 0)


def test_the_zone_asked_for_wins_where_both_clocks_keep_it() -> None:
    """No clock was changed in those days."""
    starts = [_at("02:30", back, CHICAGO) for back in range(1, 8)]
    for zones in ((CHICAGO, UTC_ZONE), (UTC_ZONE, CHICAGO)):
        found = _find(starts, zones=zones)
        assert found is not None
        assert found.zone == zones[0]
