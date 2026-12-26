"""The display filters the web UI renders durations, counts and ages through.

Each one turns a raw value into the short text a table cell shows, so the edges
are what matter: nothing / zero, a unit boundary, singular vs plural, a naive
datetime from an old row, and a timestamp in the future (agent clock skew).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.web.template_filters import (
    approval_status_variant,
    humanize_number,
    humanize_seconds,
    notification_status_variant,
    timeago,
    timeuntil,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (None, "-"),
        (0, "-"),
        (45, "45s"),
        (90, "1m 30s"),
        (3600, "1h"),
        # Seconds drop out once the duration reaches an hour.
        (3661, "1h 1m"),
        (86400, "1d"),
        (90061, "1d 1h"),
        (604800, "1w"),
        # Only the two largest units are kept.
        (604800 + 86400 + 3600, "1w 1d"),
    ],
)
def test_humanize_seconds(seconds: int | None, expected: str) -> None:
    assert humanize_seconds(seconds) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "-"),
        (0, "0"),
        (999, "999"),
        (1000, "1.0k"),
        (1234, "1.2k"),
        (1_234_567, "1.2m"),
        (1_234_567_890, "1.2b"),
        (999.9, "999"),
    ],
)
def test_humanize_number(value: int | float | None, expected: str) -> None:
    assert humanize_number(value) == expected


def _ago(**delta: float) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def test_timeago_without_a_time_is_a_dash() -> None:
    assert timeago(None) == "--"


def test_timeago_in_the_future_says_so() -> None:
    assert timeago(datetime.now(UTC) + timedelta(minutes=5)) == "in the future"


def test_timeago_under_a_second_is_just_now() -> None:
    assert timeago(_ago(seconds=0.2)) == "just now"


@pytest.mark.parametrize(
    ("delta", "short", "long", "minimal"),
    [
        ({"seconds": 30}, "30s ago", "30 seconds ago", "30s"),
        ({"minutes": 1, "seconds": 5}, "1m ago", "1 minute ago", "1m"),
        ({"hours": 5}, "5h ago", "5 hours ago", "5h"),
        ({"days": 1, "hours": 2}, "1d ago", "1 day ago", "1d"),
        ({"weeks": 3}, "3w ago", "3 weeks ago", "3w"),
    ],
)
def test_timeago_picks_the_largest_unit_in_each_style(
    delta: dict[str, float], short: str, long: str, minimal: str
) -> None:
    dt = _ago(**delta)

    assert timeago(dt) == short
    assert timeago(dt, "long") == long
    assert timeago(dt, "minimal") == minimal


def test_timeago_reads_a_naive_datetime_as_utc() -> None:
    naive = _ago(hours=2).replace(tzinfo=None)

    assert timeago(naive) == "2h ago"


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        ({"seconds": 40}, "in 40 s"),
        ({"minutes": 5}, "in 5 min"),
        # The nearest unit, so a time read a moment later still says 3 h.
        ({"hours": 2, "minutes": 59, "seconds": 50}, "in 3 h"),
        ({"minutes": 59, "seconds": 50}, "in 1 h"),
        ({"hours": 23, "minutes": 50}, "in 1 d"),
        ({"days": 20}, "in 3 w"),
    ],
)
def test_timeuntil_says_how_long_from_now(
    delta: dict[str, float], expected: str
) -> None:
    ahead = datetime.now(UTC) + timedelta(**delta)

    assert timeuntil(ahead) == expected
    assert timeuntil(ahead.replace(tzinfo=None)) == expected


def test_timeuntil_a_time_that_has_come_is_now() -> None:
    assert timeuntil(_ago(hours=2)) == "now"
    assert timeuntil(datetime.now(UTC)) == "now"


def test_timeuntil_without_a_time_is_a_dash() -> None:
    assert timeuntil(None) == "--"


@pytest.mark.parametrize(
    ("status", "variant"),
    [
        ("sent", "success"),
        ("failed", "danger"),
        ("rate_limited", "warning"),
        ("suppressed", "neutral"),
        ("anything else", "neutral"),
    ],
)
def test_a_notification_status_shows_as_its_badge_variant(
    status: str, variant: str
) -> None:
    assert notification_status_variant(status) == variant


@pytest.mark.parametrize(
    ("status", "variant"),
    [
        ("pending", "warning"),
        ("active", "success"),
        ("rejected", "danger"),
        ("archived", "neutral"),
        (None, "neutral"),
    ],
)
def test_an_approval_status_shows_as_its_badge_variant(
    status: str | None, variant: str
) -> None:
    assert approval_status_variant(status) == variant
