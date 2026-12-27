"""A latency threshold alert's comparison: its value, and whether a latency
meets it.

One set to each check's own limit (`check_limit`) tells of a check that is degraded:
up, and slower than its `latency_warn_ms`. A failing check is not, so a failing result
says nothing of it: neither its start nor its end.
"""

import math
from collections.abc import Mapping
from typing import Any


def threshold_for(
    config: Mapping[str, Any] | None, latency_warn_ms: int | None
) -> dict[str, Any]:
    """The comparison an alert's `config` makes for a check with that limit. For one
    with none, no latency is over it, so what it told of before has ended."""
    config = dict(config or {})
    if not config.pop("check_limit", False):
        return config
    value = math.inf if latency_warn_ms is None else latency_warn_ms
    return {**config, "operator": ">", "value": value, "passed_only": True}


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
    current = float(latency_ms)
    operator = (config or {}).get("operator", ">")
    if operator == ">":
        return current > threshold
    if operator == ">=":
        return current >= threshold
    if operator == "<":
        return current < threshold
    if operator == "<=":
        return current <= threshold
    if operator == "==":
        return current == threshold
    return False
