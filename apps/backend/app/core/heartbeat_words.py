"""What a heartbeat's failed result says of its job, in words.

These are the server's own words with a rule's keyword at most: what the job itself sent
is kept apart, as its text.
"""

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.display_settings import current_display_settings

FAILED_RUN = "The job reported a failed run"


def span_text(seconds: float) -> str:
    """A length of time as a person says it, in its largest whole unit."""
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 72 else f"{hours // 24} days"


def allowed_text(seconds: int) -> str:
    """A length of time that somebody set, with nothing of it left out: `90 min` is no
    hour."""
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours} h {minutes} min" if hours and minutes else span_text(seconds)


def run_time_text(seconds: float) -> str:
    """How long a run took: `3 s`, `14 min`, `2 h 22 min`."""
    whole = max(0, round(seconds))
    if whole < 120:
        return f"{whole} s"
    if whole < 7200:
        return f"{whole // 60} min"
    minutes = whole % 3600 // 60
    hours = f"{whole // 3600} h"
    return f"{hours} {minutes} min" if minutes else hours


def moment_text(at: datetime, now: datetime) -> str:
    """The time of day of `at` on the display settings' clock, whose zone it names, since
    a mail and a schedule beside it have clocks of their own; with its date when that is
    not today's."""
    display = current_display_settings()
    try:
        zone = ZoneInfo(display.timezone)
    except ZoneInfoNotFoundError, ValueError:
        zone = ZoneInfo("UTC")
    local = at.astimezone(zone)
    clock = (
        local.strftime("%H:%M")
        if display.time_format == "24h"
        else local.strftime("%-I:%M %p").lower()
    )
    clock = f"{clock} {local.tzname()}"
    if local.date() == now.astimezone(zone).date():
        return clock
    return f"{clock} on {local.strftime('%B %-d')}"


def broken_rule(
    text: str | None,
    must_contain: Sequence[str],
    must_not_contain: Sequence[str],
    *,
    whole: bool,
) -> str | None:
    """Which keyword rule a good call's `text` breaks, if any. Upper and lower case
    differ. Of a text that was not all read (`whole`), nothing says what it lacks."""
    said = text or ""
    for keyword in must_not_contain:
        if keyword in said:
            return f'The job\'s text has "{keyword}"'
    for keyword in must_contain:
        if whole and keyword not in said:
            return f'The job\'s text does not have "{keyword}"'
    return None


def failed_text(exit_status: int | None, run_seconds: float | None) -> str:
    """What a job that said it failed is told with."""
    if exit_status is None and run_seconds is None:
        return FAILED_RUN
    text = "The job failed"
    if run_seconds is not None:
        text += f" after {run_time_text(run_seconds)}"
    return text if exit_status is None else f"{text}, with exit status {exit_status}"


def unusual_text(run_seconds: float, usual_seconds: float) -> str:
    """What a run unlike the others is told with."""
    return (
        f"The job ended after {run_time_text(run_seconds)}, "
        f"and usually takes {run_time_text(usual_seconds)}"
    )


def unfinished_text(started_at: datetime, now: datetime, limit: float | None) -> str:
    """What a run that has not ended is told with, past its `limit` if it has one."""
    text = f"The job started at {moment_text(started_at, now)} and has not finished"
    return (
        text
        if limit is None
        else f"{text}, over its limit of {allowed_text(int(limit))}"
    )


def missed_text(
    waited_seconds: float | None, expected: str, *, says_starts: bool
) -> str:
    """What a call that never came is told with, `expected` "every 24 h" or "at" a time of
    its schedule. Only of a job that says when it starts is it known that it never did."""
    since = (
        "since it was made"
        if waited_seconds is None
        else f"for {span_text(waited_seconds)}"
    )
    if says_starts:
        return f"The job never started: no call {since}, expected {expected}"
    return f"No call {since}, expected {expected}"
