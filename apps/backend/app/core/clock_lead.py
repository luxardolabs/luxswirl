"""An agent's clock: how far ahead or behind the server's it runs.

A report's own timestamp is the agent's clock as it sent the report; its lead
over the server's clock as the report arrives puts the agent in one state:

- OK: no lead recorded, or the clock back within `CLOCK_CLEAR_MARGIN`.
- FAST: past `CLOCK_FIXED_MARGIN`; its results are still stored.
- REFUSING: past `RESULT_CLOCK_TOLERANCE`; its newest results may be refused.

Each state is left only past a dead band (FAST to OK at `CLOCK_CLEAR_MARGIN`,
REFUSING to FAST at `CLOCK_REFUSING_CLEAR_MARGIN`), so a clock hovering on a
line stays in one state. The agent row keeps the lead as of the last change
of state (`clock_ahead_seconds`); the state is read back from it, since every
change stores a lead on its own side of the lines (`clock_state`).

A slow clock is OK: its results are stored. How far behind it runs is kept
apart (`clock_behind_seconds`, `next_clock_lag`), so that a result's age is
read by the server's clock where silence is judged.
"""

from datetime import datetime, timedelta

from app.core.datetime_utils import utc_now
from app.models.enum_model import ClockState

# How far past the server's clock a result's timestamp may be. A result's
# timestamp is the agent's clock, and every reader of a check's status bounds
# results from below only (the newest result is the current one): a result
# stamped later than this would stand as the check's status, whatever is
# reported after it, until the clock caught up. Wide enough for an agent clock
# a little fast. A report whose clock is this far ahead is REFUSING.
RESULT_CLOCK_TOLERANCE = timedelta(minutes=5)

# How far ahead an agent's clock may be before it is shown as fast (FAST).
# Wide enough for the time a report spends in flight.
CLOCK_FIXED_MARGIN = timedelta(seconds=60)

# How close a FAST clock must come back to count as right again (OK).
CLOCK_CLEAR_MARGIN = timedelta(seconds=30)

# How far a REFUSING clock must come back before it is only FAST: a clock
# jittering around five minutes stays REFUSING rather than flip every report.
CLOCK_REFUSING_CLEAR_MARGIN = timedelta(seconds=270)

# How far behind an agent's clock may run, or drift from the lag recorded,
# before the lag is recorded anew. Well inside the grace a silence threshold
# leaves (`liveness.GRACE_SECONDS`), wider than a report spends in flight.
CLOCK_LAG_MARGIN = timedelta(seconds=30)

# How little behind a clock with a lag recorded must come to count as right
# again: one jittering around the margin keeps its lag rather than have the
# agent's row written at every report.
CLOCK_LAG_CLEAR_MARGIN = timedelta(seconds=15)

# How long after the last result refused as stamped ahead the agents page shows
# the agent's lost results ("N results lost (stamped ahead)").
FUTURE_REFUSAL_SHOWN_FOR = timedelta(hours=24)

# How many refused ids one purge batch forgets: a batch, deleted by its index
# in a transaction of its own, ends well inside the statement timeout however
# many ids one agent's reports left waiting.
FUTURE_REFUSAL_PURGE_BATCH = 10_000


def clock_state(stored_seconds: int | None) -> ClockState:
    """The state of an agent row's stored lead: none is OK, one past the
    tolerance REFUSING (only a move into REFUSING stores one), any other
    FAST (a move into FAST stores one between the clear line and the
    tolerance)."""
    if stored_seconds is None:
        return ClockState.OK
    if stored_seconds > RESULT_CLOCK_TOLERANCE.total_seconds():
        return ClockState.REFUSING
    return ClockState.FAST


def next_clock_state(current: ClockState, lead_seconds: int) -> ClockState:
    """The state a report's lead moves the agent to from `current`: into a
    state past its line, out of one only past its dead band."""
    if lead_seconds > RESULT_CLOCK_TOLERANCE.total_seconds():
        return ClockState.REFUSING
    if (
        current is ClockState.REFUSING
        and lead_seconds > CLOCK_REFUSING_CLEAR_MARGIN.total_seconds()
    ):
        return ClockState.REFUSING
    if current is ClockState.OK:
        if lead_seconds > CLOCK_FIXED_MARGIN.total_seconds():
            return ClockState.FAST
        return ClockState.OK
    if lead_seconds > CLOCK_CLEAR_MARGIN.total_seconds():
        return ClockState.FAST
    return ClockState.OK


def next_clock_lag(stored_seconds: int | None, lag_seconds: int) -> int | None:
    """The lag to keep for a clock found `lag_seconds` behind the server's,
    `stored_seconds` kept so far: none for a clock right to within the time a
    report spends in flight, and the one kept while the clock stays near it and
    past `CLOCK_LAG_CLEAR_MARGIN`, so a clock steady to a few seconds, right,
    slow or on a line, changes nothing."""
    margin = CLOCK_LAG_MARGIN.total_seconds()
    if (
        stored_seconds is not None
        and lag_seconds > CLOCK_LAG_CLEAR_MARGIN.total_seconds()
        and abs(lag_seconds - stored_seconds) <= margin
    ):
        return stored_seconds
    return lag_seconds if lag_seconds > margin else None


def shown_minutes(seconds: int) -> int:
    """`seconds` of clock lead as the badge's whole minutes, half a minute
    rounding up."""
    return (seconds + 30) // 60


def clock_refusing(stored_seconds: int | None) -> bool:
    """Whether a stored lead is REFUSING: the red badge, "results may be
    lost" (the state holds down to 270 s, where results are stored again,
    and refusal is per result, so it never says they are refused)."""
    return clock_state(stored_seconds) is ClockState.REFUSING


def future_refusal_recent(last_refusal_at: datetime | None) -> bool:
    """Whether results lost to a fast stamp are still shown: the last was
    refused within `FUTURE_REFUSAL_SHOWN_FOR`."""
    return (
        last_refusal_at is not None
        and utc_now() - last_refusal_at < FUTURE_REFUSAL_SHOWN_FOR
    )
