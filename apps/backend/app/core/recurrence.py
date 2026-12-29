"""Whether a check's outages repeat on a schedule, and which.

A schedule is a period and the moments of it at which outages begin. The rule, which
`docs/user-guide/outages.md` states for users:

- **Close to the period.** Outages of one moment begin within the check's own interval
  of each other (a check sees a failure only when it next runs) plus a slack of two
  minutes, which grows with the period to ten for a day or longer (`_width`). A period
  shorter than eight times that is too short to tell from chance, and is not looked for.
- **Enough repeats.** A moment counts from `MIN_REPEATS` outages, in different periods,
  and only when it was missed in at most three periods of ten since the first: one that
  has stopped soon is no schedule. Of a daily one that never came on a Saturday or a
  Sunday only the working days are counted, whichever day it is asked about.
- **Not chance.** Of a check that fails as often at any of its runs, so many outages at
  one moment would come less than once in two thousand such checks (`_by_chance`). How
  often it fails is taken from the hours around the moment where that is more than over
  the whole time (`_rate_around`): a check may flap at night alone, or in office hours.
  An outage begins only when the check runs, so runs are counted and not minutes. A
  check that fails now and then beside its schedule still has one, and a flapping check
  none, but for one that flaps within the same three hours or less each day: its outages
  do begin at about one time. The moments are at most six and fill at most a quarter of
  the period: outages at more than that keep no schedule worth the name.

The periods tried are those a crontab writes, from an hour to a week, on the clock of a
time zone, so a nightly job is one through a change to daylight saving time; then the
outages' own usual gap (every 5 hours, every 36), counted in elapsed time.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from math import comb
from statistics import median

_MINUTE = 60
_HOUR = 60 * _MINUTE
_DAY = 24 * _HOUR
_WEEK = 7 * _DAY
# Which day of the week it is, from Monday on.
_SATURDAY = 5

# The fewest outages at one moment of a period, and at a period of the outages' own.
MIN_REPEATS = 4
_MIN_OWN_REPEATS = 5
# The least share of the periods since the first in which the outage came.
_KEPT = 0.7
# How likely a moment may be where outages come at any time.
_CHANCE = 5e-4
# The most of a check's periods in which an outage may come to a moment by chance: in
# more, the two cannot be told apart.
_CROWDED = 0.35
# The same in the hours around it, where few outages say how often it fails.
_CROWDED_AROUND = 0.3
# The hours around a moment in which a check's other outages say how often it fails then:
# so long before it, so long after it, and how many outages are counted beside those
# there were, since a few hours with none do not say that it never fails in them.
_AROUND = (
    (_HOUR, _HOUR, 0.0),
    (3 * _HOUR, 0, 0.5),
    (0, 3 * _HOUR, 0.5),
    (3 * _HOUR, 3 * _HOUR, 0.5),
)
# The most of a period those moments fill, how many they are at most, and how many more
# are looked at for them.
_FILLED = 0.25
_MAX_MOMENTS = 6
_MORE_LOOKED_AT = 2
_CLOCK_PERIODS = (
    *(hours * _HOUR for hours in (1, 2, 3, 4, 6, 8, 12)),
    _DAY,
    _WEEK,
)
# A Monday, from which moments of a week are counted.
_EPOCH = datetime(1970, 1, 5, tzinfo=UTC)
_WEEKDAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


@dataclass(frozen=True)
class Schedule:
    """What a check's outages repeat on."""

    period: timedelta
    # The moments of the period at which they begin, in seconds from its start (the
    # week's on a Monday); none for a period no clock keeps.
    moments: tuple[int, ...]
    # Which outages begin at them, by their place in what was asked.
    members: frozenset[int]
    # In how many periods since the first an outage was due and did not come.
    missed: int
    zone: tzinfo | None

    def times(self) -> list[str]:
        """When of the day (of the week, for a weekly one) they begin."""
        period = int(self.period.total_seconds())
        if period == _WEEK:
            return [
                f"{_WEEKDAYS[moment // _DAY]} {_clock(moment % _DAY)}"
                for moment in self.moments
            ]
        return [
            _clock(moment)
            for moment in sorted(
                start + moment
                for start in range(0, _DAY, period)
                for moment in self.moments
            )
        ]


def _clock(seconds: int) -> str:
    return f"{seconds // _HOUR:02d}:{seconds % _HOUR // _MINUTE:02d}"


def _width(period: int, interval: int) -> int:
    """How far apart the outages of one moment may begin."""
    return interval + min(10 * _MINUTE, max(2 * _MINUTE, period // 144))


def _on_clock(moment: datetime, zone: tzinfo) -> int:
    """`moment` as a wall clock of `zone` shows it, in seconds."""
    return int((moment.astimezone(zone).replace(tzinfo=UTC) - _EPOCH).total_seconds())


def _by_chance(rate: float, hits: int, due: int, places: float) -> float:
    """How likely `hits` of `due` periods or more have an outage at one of `places`
    moments, when each has one with the chance `rate`."""
    tail = sum(
        comb(due, k) * rate**k * (1 - rate) ** (due - k) for k in range(hits, due + 1)
    )
    return tail * places


def _rate_around(
    others: Sequence[int],
    moment: int,
    due: int,
    span: int,
    period: int,
    width: int,
) -> float:
    """How many of a check's `others`, its outages at no moment found so far, begin in a
    second of the hours around a moment of the period, which was due `due` times from
    `moment` on, `span` seconds apart from the first to the last: the most of
    `_AROUND`."""
    if period == _WEEK:
        # A week holds a moment once, too seldom to tell: at its hour of every day.
        period, due = _DAY, span // _DAY + 1
    most = 0.0
    for before, after, more in _AROUND:
        begun = sum(
            -before <= start - moment - turn * period <= width + after
            for start in others
            for turn in [min(max(round((start - moment) / period), 0), span // period)]
        )
        # Hours that belong to two turns of a short period are counted once.
        hours = before + after + width
        most = max(most, (begun + more) / min(due * hours, span + hours))
    return most


def _due(cycles: set[int], last: int, period: int, phase: int) -> list[int]:
    """In how many periods from the first of `cycles` to `last` an outage was due: in
    all of them, or, of a daily one that never came on a Saturday or a Sunday, on the
    working days."""
    every = range(min(cycles), last + 1)
    if period != _DAY:
        return [len(every)]
    worked = {cycle for cycle in every if (cycle + phase // _DAY) % 7 < _SATURDAY}
    return [len(every), len(worked)] if cycles <= worked else [len(every)]


def _best(
    points: Sequence[tuple[int, int, int]], width: int
) -> tuple[int, dict[int, int]]:
    """The moment at which outages of the most periods begin, within `width` of each
    other: the earliest of them, and which they are, each with its period. `points` are
    (phase, period, outage), by phase, and go once round again past the period's end."""
    best = (0, 0, 0)
    held: Counter[int] = Counter()
    start = 0
    for end, (phase, cycle, _) in enumerate(points):
        held[cycle] += 1
        while phase - points[start][0] > width:
            gone = points[start][1]
            held[gone] -= 1
            if not held[gone]:
                del held[gone]
            start += 1
        if len(held) > best[0]:
            best = (len(held), start, end + 1)
    _, first, last = best
    middle = points[(first + last) // 2][0]
    # One outage a period: another beside it came by chance.
    nearest: dict[int, tuple[int, int, int]] = {}
    for point in points[first:last]:
        phase, cycle, _ = point
        if cycle not in nearest or abs(phase - middle) < abs(
            nearest[cycle][0] - middle
        ):
            nearest[cycle] = point
    return (
        min(phase for phase, _, _ in nearest.values()),
        {outage: cycle for _, cycle, outage in nearest.values()},
    )


def _fit(
    starts: Sequence[int],
    now: int,
    period: int,
    interval: int,
    *,
    repeats: int,
    periods: float = 1,
) -> tuple[list[int], frozenset[int], int] | None:
    """The moments of `period` at which the outages begin, those that do, and how many
    were missed; None when they keep no such schedule. `period` was chosen for them
    among `periods`."""
    width = _width(period, interval)
    if width * 8 > period:
        return None
    most = min(_MAX_MOMENTS, int(period * _FILLED // width))
    # How often one of so many outages comes to a given moment wherever they fall.
    seen_for = max(now, *starts) - min(starts) + width
    # Each began at a run of the check, of which so many fall within the width.
    runs = width // interval + 1
    window = runs * interval
    rate = len(starts) * window / seen_for
    if rate > _CROWDED:
        return None
    points = sorted(
        (start % period + turn * period, start // period - turn, outage)
        for outage, start in enumerate(starts)
        for turn in (0, 1)
    )
    moments: list[int] = []
    members: set[int] = set()
    missed = 0
    for _ in range(most + _MORE_LOOKED_AT):
        if not points:
            break
        phase, found = _best(points, width)
        cycles = set(found.values())
        if len(cycles) < repeats:
            break
        points = [point for point in points if point[2] not in found]
        # The last period whose moment is past, or the last outage's when it is later.
        last = max((now - phase - width) // period, *cycles)
        due = _due(cycles, last, period, phase)
        others = [start + turn * period for start, turn, _ in points if start < period]
        first = min(cycles)
        # As many moments were looked at as the check has runs in a period.
        places = periods * period / interval
        if not any(
            len(cycles) >= each * _KEPT
            and (
                here := max(
                    rate,
                    window
                    * _rate_around(
                        others,
                        phase + first * period,
                        each,
                        (last - first) * period,
                        period,
                        width,
                    ),
                )
            )
            <= _CROWDED_AROUND
            and _by_chance(here, len(cycles), each, places) <= _CHANCE
            for each in due
        ):
            continue
        if len(moments) == most:
            # They begin at more moments than a schedule has.
            return None
        moments.append(phase % period)
        members |= found.keys()
        missed += due[0] - len(cycles)
    if not moments:
        return None
    return sorted(moments), frozenset(members), missed


def _on_the_clock(
    starts: Sequence[datetime], now: datetime, every: int, zone: tzinfo
) -> Schedule | None:
    """The schedule of the shortest period that `zone`'s clock keeps, or None."""
    on_clock = [_on_clock(start, zone) for start in starts]
    for period in _CLOCK_PERIODS:
        fit = _fit(on_clock, _on_clock(now, zone), period, every, repeats=MIN_REPEATS)
        if fit is not None:
            moments, members, missed = fit
            return Schedule(
                timedelta(seconds=period), tuple(moments), members, missed, zone
            )
    return None


def find_schedule(
    starts: Sequence[datetime],
    now: datetime,
    *,
    interval: timedelta,
    zones: Sequence[tzinfo],
) -> Schedule | None:
    """The schedule on which outages that began at `starts` repeat, or None: the
    shortest period that a clock of `zones` keeps, else a gap of their own. `interval`
    is how often the check runs.

    Where a clock was changed among the outages, a job that goes by another clock still
    looks for weeks like one of its schedules that is missed now and then, with other
    outages beside it. So of the zones that keep one, it is told by the one whose
    schedule was missed, and leaves outages out, the fewest times: the first such."""
    if len(starts) < MIN_REPEATS:
        return None
    every = int(interval.total_seconds())
    kept = [
        schedule
        for zone in zones
        if (schedule := _on_the_clock(starts, now, every, zone)) is not None
    ]
    if kept:
        return min(kept, key=lambda each: each.missed - len(each.members))
    return _own_gap(starts, now, every)


def _own_gap(starts: Sequence[datetime], now: datetime, every: int) -> Schedule | None:
    """A schedule by the outages' own usual gap, whatever the time of day."""
    elapsed = sorted(int(start.timestamp()) for start in starts)
    gap = median(b - a for a, b in zip(elapsed, elapsed[1:], strict=False))
    if gap < _HOUR:
        return None
    # The gap once each start is taken for the nearest whole number of them.
    span = elapsed[-1] - elapsed[0]
    period = round(span / round(span / gap))
    fit = _fit(
        [int(start.timestamp()) for start in starts],
        int(now.timestamp()),
        period,
        every,
        repeats=_MIN_OWN_REPEATS,
        # One that differs by more than the width once they are counted is another.
        periods=span / _width(period, every),
    )
    if fit is None or len(fit[0]) != 1:
        return None
    _, members, missed = fit
    return Schedule(timedelta(seconds=period), (), members, missed, None)
