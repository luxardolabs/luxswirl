"""The time zones a form offers, beside any other that is typed."""

from functools import cache
from zoneinfo import available_timezones


@cache
def time_zone_names() -> list[str]:
    """By name: those with a place in them, and UTC."""
    return sorted(
        name for name in available_timezones() if "/" in name or name == "UTC"
    )
