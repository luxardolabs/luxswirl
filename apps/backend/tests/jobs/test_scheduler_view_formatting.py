"""What the scheduler table shows for a job's schedule, a run's duration and its status."""

from __future__ import annotations

import pytest
from app.schemas.scheduler_schema import SchedulerJobResponse
from app.services.views.scheduler_view_service import (
    STATUS_BADGE_VARIANTS,
    _format_duration,
    _format_schedule,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [(None, "-"), (0.25, "250ms"), (12.34, "12.3s"), (90, "1.5m"), (5400, "1.5h")],
)
def test_a_duration_reads_in_its_largest_unit(
    seconds: float | None, shown: str
) -> None:
    assert _format_duration(seconds) == shown


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        ({"trigger_type": "cron", "cron_expression": "0 3 * * *"}, "cron: 0 3 * * *"),
        ({"trigger_type": "cron", "cron_expression": None}, "cron: ?"),
        ({"trigger_type": "interval", "interval_seconds": 30}, "every 30s"),
        ({"trigger_type": "interval", "interval_seconds": 600}, "every 10m"),
        ({"trigger_type": "interval", "interval_seconds": 7200}, "every 2h"),
        ({"trigger_type": "manual"}, "manual"),
    ],
)
def test_a_schedule_reads_as_the_table_shows_it(fields: dict, shown: str) -> None:
    job = SchedulerJobResponse.model_construct(
        **{"cron_expression": None, "interval_seconds": None, **fields}
    )
    assert _format_schedule(job) == shown


def test_a_run_status_shows_as_its_badge_variant() -> None:
    """The colours the table used to pick in its template, as badge variants;
    any other status (a timeout among them) is neutral."""
    assert STATUS_BADGE_VARIANTS == {
        "success": "success",
        "failed": "danger",
        "warning": "warning",
        "running": "info",
    }
    assert STATUS_BADGE_VARIANTS.get("timeout", "neutral") == "neutral"
