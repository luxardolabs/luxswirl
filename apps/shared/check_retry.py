"""When a failed run of a check is tried again.

A retry starts only while it can still end before the check's next scheduled run, an
attempt being expected to last its timeout. The agent decides each retry by it, the
check form says how many of a check's retries its values leave room for, and the server
reads when a run that passed on a retry passed.
"""

# How much longer than its timeout an attempt that uses all of it lasts: the attempt is
# stopped and its result read. So a retry that would end just as the next run is due has
# no room.
_ENDING_SECONDS = 0.1


def retry_fits(left: float, retry_interval: float, attempt: float) -> bool:
    """Whether another attempt, `retry_interval` seconds from now and expected to last
    `attempt` seconds, ends within the `left` seconds before the next run."""
    return retry_interval + attempt <= left


def retries_with_room(
    interval: float, timeout: float, retry_interval: float, retries: int
) -> int:
    """How many of `retries` a run has room for when each of its attempts uses its whole
    timeout: the fewest it gets."""
    attempt = timeout + _ENDING_SECONDS
    left, room = interval - attempt, 0
    while room < retries and retry_fits(left, retry_interval, attempt):
        left -= retry_interval + attempt
        room += 1
    return room


def last_attempt_began_by(
    interval: float, timeout: float, retry_interval: float, attempts: int
) -> float:
    """How many seconds into a run of `attempts` attempts the last one began, at the
    latest: each before it used its whole timeout, and the run ended by the next one."""
    return min(max(attempts - 1, 0) * (timeout + retry_interval), interval)
