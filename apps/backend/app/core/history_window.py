"""How far back a check's history reads, and how wide its time buckets are."""

import math
from datetime import timedelta

from app.core.clock_lead import RESULT_CLOCK_TOLERANCE

# The most points a history holds, and the fewest a reader may ask for: a window
# starts inside one bucket and can end inside another.
MAX_POINTS = 500
MIN_POINTS = 2

_MINUTE = timedelta(minutes=1)
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
# The widths a history widens to, in minutes; past the last, whole days.
_WIDTHS = (1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 480, 720, 1440)


def _usual_width(window: timedelta) -> timedelta:
    hours = window / _HOUR
    if hours <= 4:
        return _MINUTE
    if hours <= 8:
        return timedelta(minutes=2)
    if hours <= 24:
        return timedelta(minutes=5)
    if hours <= 72:
        return timedelta(minutes=30)
    # The hour beyond is for a window that starts inside a bucket and for results
    # stamped ahead within the clock tolerance: a history cut to MAX_POINTS keeps its
    # oldest buckets, so one bucket too many drops the newest.
    return math.ceil((hours + 1) / (MAX_POINTS - 1)) * _HOUR


def bucket_width(window: timedelta, max_points: int | None = None) -> timedelta:
    """The width of the buckets a history of `window` is read in: a minute up to 4
    hours, 2 up to 8, 5 up to 24, 30 up to 72, else an hour or more; wider still when
    those would be more than `max_points`, and never narrower."""
    usual = _usual_width(window)
    if max_points is None:
        return usual
    # A window touches one bucket more than its length holds.
    least = (window + RESULT_CLOCK_TOLERANCE) / (max_points - 1)
    if least <= usual:
        return usual
    for minutes in _WIDTHS:
        if least <= minutes * _MINUTE:
            return minutes * _MINUTE
    return math.ceil(least / _DAY) * _DAY
