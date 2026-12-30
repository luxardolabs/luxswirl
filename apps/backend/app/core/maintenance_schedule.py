"""When a maintenance window is open.

A one-off window has a start and an end. A weekly one opens on each of its days at a
time read in its own time zone, and stays open for its duration in elapsed time: across
a clock change it ends an hour earlier or later by the wall clock. A start in the hour a
change skips opens an hour later; one in the hour it repeats opens the first time only.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from typing import NamedTuple
from zoneinfo import ZoneInfo, available_timezones

from app.models.enum_model import Weekday

# The longest a weekly window stays open, and a one-off one.
MAX_WEEKLY_MINUTES = 7 * 24 * 60
MAX_ONCE = timedelta(days=31)

_WEEK = tuple(Weekday)
_DAY = timedelta(days=1)


class Opening(NamedTuple):
    """One stretch a window is open for: its end is not part of it."""

    opens_at: datetime
    closes_at: datetime

    def holds(self, at: datetime) -> bool:
        return self.opens_at <= at < self.closes_at


def read_time_zone(name: str) -> ZoneInfo:
    """The IANA time zone `name`.

    Raises:
        ValueError: There is none, or the name is no name at all (a path).
    """
    try:
        return ZoneInfo(name)
    except OSError, ValueError, LookupError:
        raise ValueError(
            "is not a time zone: use an IANA name, such as Europe/London"
        ) from None


@cache
def time_zone_names() -> list[str]:
    """The time zones a form offers."""
    return sorted(
        name for name in available_timezones() if "/" in name or name == "UTC"
    )


@dataclass(frozen=True)
class WindowSchedule:
    """When one window is open. `ended_at` is when somebody last ended it early: the
    opening it falls in closed then, and the next opens as planned."""

    starts_at: datetime | None = None
    ends_at: datetime | None = None
    days: tuple[Weekday, ...] = ()
    start_time: time | None = None
    duration: timedelta = timedelta()
    time_zone: str = "UTC"
    ended_at: datetime | None = None

    def openings(self, since: datetime, until: datetime) -> list[Opening]:
        """Those that reach into `since` to `until`, in order."""
        found = (
            self._weekly(since, until) if self.start_time is not None else self._once()
        )
        return [
            opening
            for opening in map(self._cut, found)
            if opening.opens_at <= until
            and opening.closes_at > max(since, opening.opens_at)
        ]

    def open_at(self, at: datetime) -> Opening | None:
        """The opening `at` falls in; of two that overlap, the one that closes last."""
        return max(
            (opening for opening in self.openings(at, at) if opening.holds(at)),
            key=lambda opening: opening.closes_at,
            default=None,
        )

    def next_after(self, at: datetime) -> Opening | None:
        """The first opening that begins after `at`."""
        # A weekly window opens within a week, and a day for the clocks' sake.
        until = self.starts_at if self.starts_at is not None else at + 9 * _DAY
        return next(
            (
                opening
                for opening in self.openings(at, max(at, until))
                if opening.opens_at > at
            ),
            None,
        )

    def ended_like(self, before: WindowSchedule) -> datetime | None:
        """When a weekly window that `before` was is ended, once it is this one. The
        opening somebody ended stays ended for its day, though it now begins later."""
        ended_at = before.ended_at
        if ended_at is None or self.start_time is None or before.start_time is None:
            return ended_at
        zone = read_time_zone(before.time_zone)
        days = {
            opening.opens_at.astimezone(zone).date()
            for opening in before._weekly(ended_at, ended_at)
            if opening.holds(ended_at)
        }
        own = read_time_zone(self.time_zone)
        later = (self._opens_on(day, own) for day in days)
        return max([ended_at, *later])

    def _once(self) -> Iterable[Opening]:
        if self.starts_at is not None and self.ends_at is not None:
            yield Opening(self.starts_at, self.ends_at)

    def _weekly(self, since: datetime, until: datetime) -> Iterable[Opening]:
        try:
            zone = read_time_zone(self.time_zone)
        except ValueError:
            # One this server no longer knows: the window opens at no time, and the
            # Maintenance page says why. Read on every alert's way, it stops none.
            return
        day = (since - self.duration).astimezone(zone).date() - _DAY
        last = until.astimezone(zone).date() + _DAY
        while day <= last:
            if _WEEK[day.weekday()] in self.days:
                opens_at = self._opens_on(day, zone)
                yield Opening(opens_at, opens_at + self.duration)
            day += _DAY

    def _opens_on(self, day: date, zone: ZoneInfo) -> datetime:
        start = self.start_time or time()
        return datetime.combine(day, start, tzinfo=zone).astimezone(UTC)

    def _cut(self, opening: Opening) -> Opening:
        if self.ended_at is not None and opening.holds(self.ended_at):
            return opening._replace(closes_at=self.ended_at)
        return opening


def last_to_close[T](
    open_now: Collection[tuple[Opening, T]],
) -> T | None:
    """Of what is open at once, the one that stays open longest: what a held
    notification waits for."""
    if not open_now:
        return None
    return max(open_now, key=lambda each: each[0].closes_at)[1]


def in_week_order(days: Collection[Weekday]) -> Sequence[Weekday]:
    """`days` once each, from Monday."""
    return [day for day in _WEEK if day in days]
