"""A latency threshold alert's comparison: its value, and whether a latency
meets it."""

import operator
from collections.abc import Callable
from typing import Any

# Each comparison a threshold can name, on numbers or on a column.
COMPARISONS: dict[str, Callable[[Any, Any], Any]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
}


def threshold_value(config: dict[str, Any] | None) -> float | None:
    """A latency threshold's value as a number, or None when it has none it
    can compare (another metric, no value, not a number, one too large)."""
    config = config or {}
    if config.get("metric", "latency_ms") != "latency_ms":
        return None
    value = config.get("value")
    # trigger_config is free-form JSON: a number or a numeric string compares.
    if value is None or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError, OverflowError:
        return None


def latency_breaches(latency_ms: float | None, config: dict[str, Any] | None) -> bool:
    """Whether `latency_ms` meets the threshold's comparison (e.g. > 1000)."""
    threshold = threshold_value(config)
    if threshold is None or latency_ms is None:
        return False
    compare = COMPARISONS.get((config or {}).get("operator", ">"))
    return compare is not None and bool(compare(float(latency_ms), threshold))
