"""What the check form says of its retries: how many its values leave room for."""

from app.core.check_config import UNSET_RUNS_AS
from app.shared.check_retry import retries_with_room

# What a check stored with no retry interval of its own waits.
_RETRY_INTERVAL_SECONDS = 30


def _number(entered: str | int | None, unset: int) -> int:
    """A field as entered; blank, or not yet a number, as what the agent uses."""
    try:
        return max(int(str(entered).strip()), 0) or unset
    except ValueError:
        return unset


def retry_room(
    interval: str | int | None,
    timeout: str | int | None,
    retries: str | int | None,
    retry_interval: str | int | None,
) -> str:
    """How many of a check's retries a failed run has room for, in words."""
    every = _number(interval, int(UNSET_RUNS_AS["interval_seconds"]))
    asked = min(_number(retries, int(UNSET_RUNS_AS["retry_attempts"])), 10)
    if not asked:
        return "No retry: a run is reported as its one attempt went."
    room = retries_with_room(
        every,
        _number(timeout, int(UNSET_RUNS_AS["timeout_seconds"])),
        _number(retry_interval, _RETRY_INTERVAL_SECONDS),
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
