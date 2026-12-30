"""A length of time as a form takes and shows it: a number and its unit."""

from typing import Any

# A length of time is typed in the largest unit it is whole in.
SPAN_UNITS = {"days": 86_400, "hours": 3_600, "minutes": 60}


def typed_span(seconds: int) -> tuple[int, str]:
    """`seconds` as a person would type it."""
    for unit, size in SPAN_UNITS.items():
        if seconds % size == 0:
            return seconds // size, unit
    return max(1, round(seconds / 60)), "minutes"


def span_seconds(form: dict[str, Any], name: str) -> int:
    """The field `name` in seconds.

    Raises:
        ValueError: Its unit is none the form offers.
    """
    unit = SPAN_UNITS.get(form[f"{name}_unit"])
    if unit is None:
        raise ValueError("Choose minutes, hours or days")
    return int(form[name]) * unit
