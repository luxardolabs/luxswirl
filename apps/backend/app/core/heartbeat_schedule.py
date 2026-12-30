"""When a heartbeat's job runs next: a cron line, or a systemd timer's OnCalendar lines.

Each is read by its own rules. A cron line takes a date or a weekday when it gives both,
and by a clock change a job set for a time of day runs once: soon after a time the change
skips, and at the first of two it repeats (Debian's cron, as `cronsim` reads it). An
OnCalendar line takes both together (`core/on_calendar.py`), and several lines are one
schedule that has the times of all.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property
from itertools import pairwise
from zoneinfo import ZoneInfo

from cronsim import CronSim, CronSimError

from app.core.maintenance_schedule import read_time_zone
from app.core.on_calendar import OnCalendar
from app.models.enum_model import HeartbeatScheduleType

# What a schedule may cost to read and to work out.
MAX_LINES = 10
MAX_LINE_LENGTH = 200
# The times a preview answers with.
PREVIEW_TIMES = 5
# The times looked at to tell how far apart they are.
_COMPARED = 10
# The pass that notices a missed call runs once a minute.
_CLOSEST = timedelta(minutes=1)

_CRON_NAMES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}

type _Line = tuple[ZoneInfo, Callable[[datetime], datetime | None]]


def tidy_line(line: str) -> str:
    """A line as it is stored: one space between its words, and without the name a
    timer's unit file has before it."""
    line = " ".join(line.split())
    name, equals, rest = line.partition("=")
    return rest.strip() if equals and name.strip() == "OnCalendar" else line


def _cron(line: str, zone: ZoneInfo) -> _Line:
    fields = _CRON_NAMES.get(line.lower(), line)
    if fields.startswith("@"):
        raise ValueError(
            f"{line!r} is no time a call can be expected at: "
            f"{', '.join(_CRON_NAMES)} are"
        )
    if len(fields.split()) != 5:
        raise ValueError(
            "a cron line has five fields, minute, hour, day of the month, month and "
            "day of the week, and no command: 0 2 * * *"
        )

    def after(moment: datetime) -> datetime | None:
        found = next(CronSim(fields, moment.astimezone(zone)), None)
        return None if found is None else found.astimezone(UTC)

    try:
        CronSim(fields, datetime.now(zone))
    except CronSimError as e:
        field = str(e).removeprefix("Bad ")
        raise ValueError(f"its {field} is wrong, or never comes") from None
    return zone, after


def _on_calendar(line: str, zone: ZoneInfo) -> _Line:
    read = OnCalendar.read(line, zone)
    return read.zone, read.after


_READERS = {
    HeartbeatScheduleType.CRON: _cron,
    HeartbeatScheduleType.ON_CALENDAR: _on_calendar,
}


@dataclass(frozen=True)
class JobSchedule:
    """The times a job runs at."""

    type: HeartbeatScheduleType
    lines: tuple[str, ...]
    time_zone: str

    @cached_property
    def _read(self) -> list[_Line]:
        if self.type is HeartbeatScheduleType.CRON and len(self.lines) > 1:
            raise ValueError("a cron schedule is one line")
        zone = read_time_zone(self.time_zone)
        found = []
        for line in self.lines:
            try:
                found.append(_READERS[self.type](line, zone))
            except ValueError as e:
                raise ValueError(f"{line!r}: {e}") from None
        return found

    def after(self, moment: datetime) -> datetime | None:
        """Its first time after `moment`, in UTC; None when it never comes again."""
        times = (after(moment) for _, after in self._read)
        return min((at for at in times if at is not None), default=None)

    def times(self, since: datetime, count: int = PREVIEW_TIMES) -> list[datetime]:
        """Its next `count` times after `since`, or as many as it has, each in the time
        zone of its line."""
        moments = [(after(since), zone, after) for zone, after in self._read]
        found: list[datetime] = []
        while len(found) < count:
            coming = [each for each in moments if each[0] is not None]
            if not coming:
                break
            at, zone, _ = min(coming, key=_first)
            assert at is not None
            found.append(at.astimezone(zone))
            moments = [
                (after(at) if when == at else when, own, after)
                for when, own, after in moments
            ]
        return found

    def shown(self, moment: datetime) -> str:
        """`moment` by the clock of its time zone, as a message says it."""
        try:
            local, name = (
                moment.astimezone(read_time_zone(self.time_zone)),
                self.time_zone,
            )
        except ValueError:
            local, name = moment.astimezone(UTC), "UTC"
        return f"{local:%Y-%m-%d %H:%M} {name}"

    def longest_gap(self, since: datetime) -> timedelta | None:
        """The longest time between two of its next runs; None when there is one."""
        return max(_gaps(self.times(since, _COMPARED)), default=None)

    def require_comes(self, since: datetime) -> None:
        """
        Raises:
            ValueError: A line cannot be read, and why, or it never comes after
                `since`, or more often than a call can be missed.
        """
        times = self.times(since, _COMPARED)
        if not times:
            raise ValueError("The schedule never comes again")
        if min(_gaps(times), default=_CLOSEST) < _CLOSEST:
            raise ValueError("The schedule comes more than once a minute")


def _first(each: tuple[datetime | None, ZoneInfo, object]) -> datetime:
    return each[0] or datetime.max.replace(tzinfo=UTC)


def _gaps(times: Sequence[datetime]) -> list[timedelta]:
    """The time from each of `times` to the next, in elapsed time."""
    # In UTC: two times of one zone are compared by the wall clock alone.
    return [b - a for a, b in pairwise(at.astimezone(UTC) for at in times)]
