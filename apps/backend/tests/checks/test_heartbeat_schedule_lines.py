"""When a cron line and an OnCalendar line come next, each by its own rules."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from app.core.heartbeat_schedule import JobSchedule, tidy_line
from app.core.on_calendar import OnCalendar
from app.models.enum_model import HeartbeatScheduleType
from app.schemas.heartbeat_schema import HeartbeatSchedule

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
_SYSTEMD = [
    line.split(" | ")
    for line in (Path(__file__).parent / "systemd_calendar.txt").read_text().split("\n")
    if line and not line.startswith("#")
]


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _next(schedule: JobSchedule, since: datetime, count: int = 5) -> list[str]:
    """Its next times by the clock of their zone, with its offset."""
    return [f"{at:%Y-%m-%d %H:%M %z}" for at in schedule.times(since, count)]


def _cron(line: str, zone: str = "UTC") -> JobSchedule:
    return JobSchedule(HeartbeatScheduleType.CRON, (line,), zone)


def _timer(*lines: str, zone: str = "UTC") -> JobSchedule:
    return JobSchedule(HeartbeatScheduleType.ON_CALENDAR, lines, zone)


@pytest.mark.parametrize(
    ("base", "line", "answer"),
    _SYSTEMD,
    ids=[f"{line} from {base}" for base, line, _ in _SYSTEMD],
)
def test_an_on_calendar_line_comes_when_systemd_says(
    base: str, line: str, answer: str
) -> None:
    if answer == "refused":
        with pytest.raises(ValueError):
            OnCalendar.read(line, ZoneInfo("UTC"))
        return
    found = _timer(line).times(_utc(base))
    expected = [] if answer == "never" else [_utc(at) for at in answer.split(", ")]
    assert [at.astimezone(UTC) for at in found] == expected


class _Counted(tzinfo):
    """A time zone that counts how often it is asked."""

    def __init__(self, name: str) -> None:
        self.zone, self.asked = ZoneInfo(name), 0

    def utcoffset(self, at: datetime | None) -> timedelta | None:
        self.asked += 1
        return at and at.replace(tzinfo=self.zone).utcoffset()

    def dst(self, at: datetime | None) -> timedelta | None:
        return at and at.replace(tzinfo=self.zone).dst()

    def tzname(self, at: datetime | None) -> str | None:
        return at and at.replace(tzinfo=self.zone).tzname()

    def fromutc(self, at: datetime) -> datetime:
        self.asked += 1
        return self.zone.fromutc(at.replace(tzinfo=self.zone)).replace(tzinfo=self)


@pytest.mark.parametrize(
    ("line", "since", "answer"),
    [
        # Each second of the hour that the clocks skip, and no other, in every year.
        ("Sun *-03-25..31 02:*:*", "2026-12-30 12:00", None),
        ("Sun *-03-25..31 02..03:*:*", "2026-12-30 12:00", "2027-03-28 01:00"),
        ("*-*-* 02:59:59", "2027-03-28 00:30", "2027-03-29 00:59:59"),
        # Each second of the hour that comes twice, asked for in the second of the two.
        ("*-10-31 02:*:*", "2027-10-31 01:10", "2028-10-31 01:00"),
        ("*-10-31 02..03:*:*", "2027-10-31 01:10", "2027-10-31 02:00"),
    ],
)
def test_a_clock_change_is_passed_in_few_steps(
    line: str, since: str, answer: str | None
) -> None:
    """Anybody who may see a preview, or holds a group's key, sends a line, which is
    worked out while every other request waits."""
    zone = _Counted("Europe/Berlin")
    read = replace(OnCalendar.read(line, ZoneInfo("UTC")), zone=cast(ZoneInfo, zone))
    assert read.after(_utc(since)) == (answer and _utc(answer))
    assert zone.asked < 20_000


def test_a_repeated_hour_is_the_first_one_for_a_timer() -> None:
    """In the second 01:00 of an autumn night, a timer has gone off already."""
    second = _utc("2027-10-31 01:10")
    assert _next(_timer("*-*-* 01:30", zone="Europe/London"), second, 1) == [
        "2027-11-01 01:30 +0000"
    ]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # A date or a weekday, when both are given.
        ("0 0 13 * 5", ["2027-01-01 00:00 +0000", "2027-01-08 00:00 +0000"]),
        # Both, when one of them begins with a star.
        ("0 0 */2 * 1", ["2027-01-11 00:00 +0000", "2027-01-25 00:00 +0000"]),
        ("0 9 * * mon-fri", ["2026-12-31 09:00 +0000", "2027-01-01 09:00 +0000"]),
        ("0 9 * * 7", ["2027-01-03 09:00 +0000", "2027-01-10 09:00 +0000"]),
        ("@daily", ["2026-12-31 00:00 +0000", "2027-01-01 00:00 +0000"]),
        ("@Monthly", ["2027-01-01 00:00 +0000", "2027-02-01 00:00 +0000"]),
        ("0 2 29 2 *", ["2028-02-29 02:00 +0000", "2032-02-29 02:00 +0000"]),
    ],
)
def test_a_cron_line_comes_as_cron_reads_it(line: str, expected: list[str]) -> None:
    assert _next(_cron(line), _NOW, 2) == expected


@pytest.mark.parametrize(
    ("line", "since", "expected"),
    [
        # 01:00 to 02:00 is skipped: a nightly job runs as the clock moves.
        (
            "30 1 * * *",
            "2027-03-27 12:00",
            ["2027-03-28 02:00 +0100", "2027-03-29 01:30 +0100"],
        ),
        # 01:00 to 02:00 comes twice: a nightly job runs the first time.
        (
            "30 1 * * *",
            "2027-10-30 12:00",
            ["2027-10-31 01:30 +0100", "2027-11-01 01:30 +0000"],
        ),
        # One that runs every half hour goes on through both.
        (
            "*/30 * * * *",
            "2027-10-31 00:10",
            ["2027-10-31 01:30 +0100", "2027-10-31 01:00 +0000"],
        ),
    ],
)
def test_a_cron_job_runs_once_across_a_clock_change(
    line: str, since: str, expected: list[str]
) -> None:
    assert _next(_cron(line, "Europe/London"), _utc(since), 2) == expected


def test_several_lines_are_one_schedule_each_in_its_own_zone() -> None:
    both = _timer(
        "Mon..Fri 02:00", "Fri,Sat 04:00 America/New_York", zone="Europe/London"
    )
    assert _next(both, _NOW, 4) == [
        "2026-12-31 02:00 +0000",
        "2027-01-01 02:00 +0000",
        "2027-01-01 04:00 -0500",
        "2027-01-02 04:00 -0500",
    ]


@pytest.mark.parametrize(
    ("schedule", "why"),
    [
        (_cron("0 0 */31 2 1#5"), "never comes again"),
        (_timer("2020-*-*"), "never comes again"),
        (_timer("Mon *-02-30"), "never comes again"),
        (_timer("*:*:0/10"), "more than once a minute"),
        (_timer("02:00:00", "02:00:30"), "more than once a minute"),
    ],
)
def test_one_that_no_call_can_be_missed_of_is_refused(
    schedule: JobSchedule, why: str
) -> None:
    with pytest.raises(ValueError, match=why):
        schedule.require_comes(_NOW)


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        ({"lines": ["0 2 * * * /opt/backup.sh"]}, "five fields"),
        ({"lines": ["@reboot"]}, "@daily"),
        ({"lines": ["0 25 * * *"]}, "hour is wrong"),
        ({"lines": ["0 2 30 2 *"]}, "never comes"),
        ({"lines": ["0 2 * * *", "0 3 * * *"]}, "one line"),
        ({"lines": []}, "at least 1"),
        ({"lines": ["0 2 * * *"], "time_zone": "Mars/Olympus"}, "not a time zone"),
        ({"type": "on_calendar", "lines": ["*/5"]}, r"\*:0/5 is every five minutes"),
        ({"type": "on_calendar", "lines": ["02:00:00.5"]}, "whole second"),
        ({"type": "on_calendar", "lines": ["@1798700000"]}, "no date"),
        ({"type": "on_calendar", "lines": ["daily"] * 11}, "at most 10"),
        ({"type": "on_calendar", "lines": ["1," * 150 + "1:00"]}, "at most 200"),
    ],
)
def test_a_line_that_cannot_be_read_is_refused_in_words(
    typed: dict[str, object], why: str
) -> None:
    # A pydantic refusal is a ValueError too: a field's own limit.
    with pytest.raises(ValueError, match=why):
        HeartbeatSchedule.model_validate(
            {"type": "cron", **typed}
        ).times().require_comes(_NOW)


def test_a_line_is_kept_as_its_file_has_it_but_for_the_name_and_spaces() -> None:
    assert tidy_line(" OnCalendar = Mon   02:00 ") == "Mon 02:00"
    assert tidy_line("0\t2  * * *") == "0 2 * * *"
