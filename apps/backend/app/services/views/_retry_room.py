"""What the check form says of its retries: how many its values leave room for."""

from app.core.check_config import UNSET_RUNS_AS
from app.shared.check_retry import retries_with_room

# What a check stored with no retry interval of its own waits.
_RETRY_INTERVAL_SECONDS = 30
# The most the form takes for each of its fields.
MOST = {
    "interval": 86400,
    "timeout_seconds": 300,
    "retry_attempts": 10,
    "retry_interval_seconds": 300,
}


def _number(entered: str | int | None, unset: int, most: int) -> int:
    """A field as entered, `most` at most; blank, or not yet a number, as what the agent
    uses."""
    try:
        # Its first digits say that a number is too large, however long it is.
        return min(max(int(str(entered).strip()[:9]), 0), most) or unset
    except ValueError:
        return unset


def retry_room(
    interval: str | int | None,
    timeout: str | int | None,
    retries: str | int | None,
    retry_interval: str | int | None,
) -> str:
    """How many of a check's retries a failed run has room for, in words."""
    every = _number(interval, int(UNSET_RUNS_AS["interval_seconds"]), MOST["interval"])
    asked = _number(
        retries, int(UNSET_RUNS_AS["retry_attempts"]), MOST["retry_attempts"]
    )
    if not asked:
        return "No retry: a run is reported as its one attempt went."
    room = retries_with_room(
        every,
        _number(
            timeout, int(UNSET_RUNS_AS["timeout_seconds"]), MOST["timeout_seconds"]
        ),
        _number(
            retry_interval, _RETRY_INTERVAL_SECONDS, MOST["retry_interval_seconds"]
        ),
        asked,
    )
    if room == asked:
        many = "the retry" if asked == 1 else f"all {asked} retries"
        return f"There is room for {many} before the next run."
    return (
        f"There is room for {room or 'none'} of {asked} "
        f"{'retry' if asked == 1 else 'retries'} when each attempt times out: a retry "
        f"starts only if it can end before the next run, {every} s after this one."
    )
