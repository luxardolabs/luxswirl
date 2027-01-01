"""When a systemd timer's OnCalendar line comes next, read as systemd.time(7) has it.

`Mon..Fri *-*-* 02:00:00 Europe/London`: a weekday and a date given together must both
hold, `~` counts the days of a month from its end, and the zone may be left out. Not read
are fractions of a second and a moment in Unix time (`@1798700000`).

A time that a clock change skips does not come that day, and one that it repeats comes the
first time alone, as a timer does that works out its next time as it goes off.
"""

import re
from calendar import monthrange
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core.maintenance_schedule import read_time_zone

_FIRST_YEAR, _LAST_YEAR = 1970, 2199
_DAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_EVERY_DAY = frozenset(range(7))
_SHORTHANDS = {
    "minutely": "*-*-* *:*:00",
    "hourly": "*-*-* *:00:00",
    "daily": "*-*-* 00:00:00",
    "weekly": "Mon *-*-* 00:00:00",
    "monthly": "*-*-01 00:00:00",
    "quarterly": "*-01,04,07,10-01 00:00:00",
    "semiannually": "*-01,07-01 00:00:00",
    "semi-annually": "*-01,07-01 00:00:00",
    "biannually": "*-01,07-01 00:00:00",
    "bi-annually": "*-01,07-01 00:00:00",
    "yearly": "*-01-01 00:00:00",
    "annually": "*-01-01 00:00:00",
}
_PART = re.compile(r"([0-9]{1,9})(?:\.\.([0-9]{1,9}))?(?:/([0-9]{1,9}))?")
_DATE = re.compile(r"(?:([^-~]+)-)?([^-~]+)([-~])([^-~]+)")


def _part(text: str, first: int, last: int, *, year: bool, what: str) -> range:
    """The values one part of a list names: `5`, `1..5`, `0/15` or `1..20/5`."""
    refused = ValueError(f"cannot read {text!r} as {what}")
    found = _PART.fullmatch(text)
    if found is None:
        raise refused
    start, stop, step = (None if part is None else int(part) for part in found.groups())
    assert start is not None
    if year:
        start = _whole_year(start)
        stop = None if stop is None else _whole_year(stop)
    if not first <= start <= last or step == 0:
        raise refused
    if stop is not None:
        if not start <= stop <= last:
            raise refused
        return range(start, stop + 1, step or 1)
    if step is None:
        return range(start, start + 1)
    if start + step > last:
        raise ValueError(f"{text!r} never repeats: {what} goes to {last}")
    return range(start, last + 1, step)


def _whole_year(year: int) -> int:
    """A year of two digits as systemd reads it."""
    return year + 2000 if year < 70 else year + 1900 if year < 100 else year


def _values(text: str, first: int, last: int, what: str) -> tuple[int, ...]:
    """What a list names, in order; `*` is every value."""
    if text == "*":
        return tuple(range(first, last + 1))
    named: set[int] = set()
    for part in text.split(","):
        named.update(_part(part, first, last, year=what == "a year", what=what))
    return tuple(sorted(named))


def _days_from_the_end(text: str) -> tuple[int, ...]:
    """The days `~` names, counted from a month's last, which is 1. A repetition runs
    towards the end of the month: `7/1` is its last seven days."""
    if text == "*":
        raise ValueError("a date after ~ names its days: *-*~1 is the last of a month")
    named: set[int] = set()
    for part in text.split(","):
        start, slash, step = part.partition("/")
        if slash and ".." not in start:
            first = _part(start, 1, 28, year=False, what="a day")[0]
            down = _part(step, 1, 28, year=False, what="a day")[0]
            if down >= first:
                raise ValueError(f"{part!r} never repeats before the month ends")
            named.update(range(first, 0, -down))
        else:
            named.update(_part(part, 1, 28, year=False, what="a day"))
    return tuple(sorted(named))


def _weekday(name: str) -> int:
    for number, day in enumerate(_DAYS):
        if name in (day, day[:3]):
            return number
    raise ValueError(f"{name!r} is no day of the week: Mon or Monday")


def _weekdays(text: str) -> frozenset[int]:
    """The days of the week a list names. systemd allows a comma after the last."""
    named: set[int] = set()
    for part in text.lower().removesuffix(",").split(","):
        first, _, last = part.replace("-", "..").partition("..")
        start = _weekday(first)
        stop = _weekday(last) if last or part != first else start
        if stop < start:
            raise ValueError(f"{part!r} runs backwards: a week begins on Monday")
        named.update(range(start, stop + 1))
    return frozenset(named)


def _first_second(
    start: datetime, stop: datetime, holds: Callable[[datetime], bool]
) -> datetime:
    """The first whole second after `start` that `holds` is true of, found by halves: it
    is false of `start`, true of `stop`, and turns once between them."""
    low, high = 0, int((stop - start).total_seconds())
    while high - low > 1:
        middle = (low + high) // 2
        if holds(start + timedelta(seconds=middle)):
            high = middle
        else:
            low = middle
    return start + timedelta(seconds=high)


@dataclass(frozen=True)
class OnCalendar:
    """One line. `from_the_end` says that `days` count from the end of the month."""

    weekdays: frozenset[int]
    years: tuple[int, ...]
    months: tuple[int, ...]
    days: tuple[int, ...]
    from_the_end: bool
    hours: tuple[int, ...]
    minutes: tuple[int, ...]
    seconds: tuple[int, ...]
    zone: ZoneInfo

    @staticmethod
    def read(line: str, zone: ZoneInfo) -> OnCalendar:
        """The line, in `zone` unless it names its own.

        Raises:
            ValueError: It is no OnCalendar line, and why.
        """
        words = line.split()
        if len(words) > 1 and _names_a_zone(words[-1]):
            name = words.pop()
            try:
                zone = read_time_zone("UTC" if name.upper() == "UTC" else name)
            except ValueError as e:
                raise ValueError(f"{name!r} {e}") from None
        if len(words) == 1:
            words = _SHORTHANDS.get(words[0].lower(), words[0]).split()
        if not words:
            raise ValueError("the line is empty")
        weekdays = _EVERY_DAY
        if words[0][0].isalpha():
            weekdays = _weekdays(words.pop(0))
        clock = words.pop() if words and ":" in words[-1] else "00:00:00"
        day = words.pop() if words else "*-*-*"
        if words:
            raise ValueError(
                "it is read as [weekdays] [date] [time] [time zone], such as "
                "Mon..Fri *-*-* 02:00:00 Europe/London"
            )
        found = _DATE.fullmatch(day)
        if found is None:
            raise ValueError(
                f"{day!r} is no date, such as *-*-01, and no time, which has its hours: "
                "*:0/5 is every five minutes"
            )
        years, months, mark, days = found.groups()
        parts = clock.split(":")
        if len(parts) > 3:
            raise ValueError(f"{clock!r} is no time: HH:MM or HH:MM:SS")
        return OnCalendar(
            weekdays=weekdays,
            years=_values(years or "*", _FIRST_YEAR, _LAST_YEAR, "a year"),
            months=_values(months, 1, 12, "a month"),
            days=_days_from_the_end(days)
            if mark == "~"
            else _values(days, 1, 31, "a day"),
            from_the_end=mark == "~",
            hours=_values(parts[0], 0, 23, "an hour"),
            minutes=_values(parts[1], 0, 59, "a minute"),
            seconds=_values(parts[2] if parts[2:] else "0", 0, 59, "a whole second"),
            zone=zone,
        )

    def after(self, moment: datetime) -> datetime | None:
        """Its first time after `moment`, in UTC; None when it never comes again.

        What a clock change skips, or has had already, is passed in one step, and never
        second by second: a line can name every second of such an hour, and no other,
        for each year there is."""
        local = moment.astimezone(self.zone).replace(tzinfo=None)
        for day in self._days_from(local.date()):
            since = max(local, datetime.combine(day, time()))
            while since.date() == day:
                clock = next(self._clocks_from(since.time()), None)
                if clock is None:
                    break
                named = datetime.combine(day, clock)
                if (there := self._there(named)) != named:
                    since = _first_second(
                        named, there, lambda at: self._there(at) == at
                    )
                elif (at := self._at(named)) <= moment:
                    stop = named + (moment - at) + timedelta(seconds=1)
                    since = _first_second(named, stop, lambda at: self._at(at) > moment)
                else:
                    return at
        return None

    def _at(self, clock: datetime) -> datetime:
        """The moment the zone's clock shows `clock`, the first time it does, in UTC."""
        return clock.replace(tzinfo=self.zone).astimezone(UTC)

    def _there(self, clock: datetime) -> datetime:
        """`clock`, or, of one that a clock change skips, what the clock shows instead."""
        return self._at(clock).astimezone(self.zone).replace(tzinfo=None)

    def _days_from(self, first: date) -> Iterator[date]:
        """Every day of it from `first` on, in order."""
        for year in self.years:
            if year < first.year:
                continue
            for month in self.months:
                if (year, month) < (first.year, first.month):
                    continue
                length = monthrange(year, month)[1]
                days = (
                    [length + 1 - day for day in reversed(self.days)]
                    if self.from_the_end
                    else [day for day in self.days if day <= length]
                )
                for day in (date(year, month, day) for day in days):
                    if day >= first and day.weekday() in self.weekdays:
                        yield day

    def _clocks_from(self, first: time) -> Iterator[time]:
        """Every time of day of it from `first` on, in order."""
        first = first.replace(microsecond=0)
        for hour in self.hours:
            if hour < first.hour:
                continue
            for minute in self.minutes:
                if (hour, minute) < (first.hour, first.minute):
                    continue
                for second in self.seconds:
                    clock = time(hour, minute, second)
                    if clock >= first:
                        yield clock


def _names_a_zone(word: str) -> bool:
    """Whether a line's last word is its time zone, by its look: no weekday, date or
    time begins with a letter but a weekday, which has nothing after it."""
    return word[0].isalpha()
