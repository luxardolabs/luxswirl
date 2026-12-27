"""A check's own latency limits.

`latency_warn_ms`: past it a check that is up is degraded. It stays up, so its uptime,
its outages and the checks that depend on it go on as they are; every place that draws
it says so too. Judged by the slowest of the latest results of the agents that run it
now, the figure a latency threshold alert goes by.

`latency_fail_ms`: past it the agent reports the run as failed.
"""

from collections.abc import Iterable
from typing import Any

from app.core.exceptions import ValidationException

# The longest a check may take to answer: its timeout's own limit, in milliseconds.
MAX_LATENCY_LIMIT_MS = 300_000


def over_limit(latency_ms: float | None, limit_ms: int | None) -> bool:
    """Whether a latency passes a limit; never without either."""
    return latency_ms is not None and limit_ms is not None and latency_ms > limit_ms


def slowest(latencies: Iterable[float | None]) -> float | None:
    """The longest of the latencies known; None with none."""
    return max((ms for ms in latencies if ms is not None), default=None)


def minute_degraded(
    runs: Iterable[tuple[bool, float | None]], limit_ms: int | None
) -> bool:
    """Whether a minute's runs, each its success and latency, all passed and one was
    over the limit."""
    runs = list(runs)
    return all(ok for ok, _ in runs) and over_limit(
        slowest(ms for _, ms in runs), limit_ms
    )


def require_limits(warn_ms: int | None, fail_ms: int | None) -> None:
    """Refuse a limit that degrades a check only once it has failed.

    Raises:
        ValidationException: The warning limit is not below the failing one.
    """
    if warn_ms is not None and fail_ms is not None and warn_ms >= fail_ms:
        raise ValidationException(
            f"latency_warn_ms ({warn_ms}) must be below latency_fail_ms ({fail_ms}): "
            "a check past the second is down, not degraded"
        )


def require_limits_after(
    update_data: dict[str, Any], warn_ms: int | None, fail_ms: int | None
) -> None:
    """Refuse an edit that leaves a check with such limits; one that names neither is
    not judged by those stored (`warn_ms`, `fail_ms`)."""
    if {"latency_warn_ms", "latency_fail_ms"} & update_data.keys():
        require_limits(
            update_data.get("latency_warn_ms", warn_ms),
            update_data.get("latency_fail_ms", fail_ms),
        )
