"""When a summary report is due.

A weekly report is due on its day, a monthly one on its day of the month (the last day of
a shorter month), each at a time read in its own time zone. Every such day has one moment:
in the hour a clock change skips it is an hour later, and in the hour it repeats the first
one only. So no change of the clocks sends a report twice, or not at all.
"""

import calendar
import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from app.core.maintenance_schedule import read_time_zone
from app.models.enum_model import ReportFrequency, Weekday

_DAY = timedelta(days=1)
_HOUR = timedelta(hours=1)
_WEEK = tuple(Weekday)
# How late a report may be made and still be about its usual hours alone.
_ON_TIME = timedelta(minutes=10)
# The longest one looks back, however late it is: results are kept 90 days as shipped.
_MOST_HOURS = 90 * 24
# How long a report made because somebody asked looks back.
_USUAL_HOURS = {ReportFrequency.WEEKLY: 7 * 24, ReportFrequency.MONTHLY: 30 * 24}


@dataclass(frozen=True)
class ReportSchedule:
    """When one report is due."""

    frequency: ReportFrequency
    send_time: time
    time_zone: str
    weekday: Weekday | None = None
    month_day: int | None = None

    def next_after(self, at: datetime) -> datetime | None:
        """The first moment after `at` it is due; None in a time zone this server does
        not know."""
        return next((due_at for due_at in self._from(at, _DAY) if due_at > at), None)

    def last_before(self, at: datetime) -> datetime | None:
        """The last moment before `at` it was due; None as `next_after` says."""
        return next((due_at for due_at in self._from(at, -_DAY) if due_at < at), None)

    def _from(self, at: datetime, step: timedelta) -> Iterator[datetime]:
        """The moments it is due, one after another, from the day beside `at`: a clock
        change moves one by hours, never past that day."""
        try:
            zone = read_time_zone(self.time_zone)
        except ValueError:
            return
        day = at.astimezone(zone).date() - step
        while True:
            if self._is_due_on(day):
                due_at = datetime.combine(day, self.send_time, tzinfo=zone)
                yield due_at.astimezone(UTC)
            day += step

    def _is_due_on(self, day: date) -> bool:
        if self.frequency == ReportFrequency.WEEKLY:
            return _WEEK[day.weekday()] == self.weekday
        last = calendar.monthrange(day.year, day.month)[1]
        return day.day == min(self.month_day or 1, last)


def usual_hours(frequency: ReportFrequency) -> int:
    """How many hours a report made by hand looks back: 7 days, or 30."""
    return _USUAL_HOURS[frequency]


def hours_since(due_before: datetime, now: datetime) -> int:
    """How many hours the report made `now` looks back: to when the one before it was
    due, so that nothing falls between two reports, a late one included."""
    return min(max(1, math.ceil((now - due_before - _ON_TIME) / _HOUR)), _MOST_HOURS)
