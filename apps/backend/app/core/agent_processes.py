"""When an agent holds far more processes than its checks can need.

A browser check starts about 7 processes and a ping one, and an agent runs some fifteen
browsers at once at most, so an ordinary agent holds up to about a hundred. One that
holds more than `FAR_OVER` is not clearing what its checks leave behind, and at its
container's limit (`pids_limit`) no check of it can start one.
"""

FAR_OVER = 300


def far_over(subprocess_count: int | None) -> bool:
    """Whether an agent that reported `subprocess_count` holds far too many."""
    return subprocess_count is not None and subprocess_count > FAR_OVER
