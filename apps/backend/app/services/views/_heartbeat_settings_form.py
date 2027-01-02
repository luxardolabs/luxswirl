"""The settings of a heartbeat as a form draws and sends them: a heartbeat's own form,
and that of a group, whose defaults they are for each heartbeat its key makes."""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.heartbeat_schema import (
    DEFAULT_GRACE_SECONDS,
    HeartbeatCreate,
    HeartbeatResponse,
)
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.views._heartbeat_schedule_form import (
    EVERY,
    schedule_fields,
    typed_schedule,
)
from app.services.views._heartbeat_spans import SPAN_UNITS, span_seconds, typed_span

_DAY = SPAN_UNITS["days"]


def _span(name: str, label: str, seconds: int, text: str) -> dict[str, Any]:
    value, unit = typed_span(seconds)
    return {"name": name, "label": label, "help": text, "value": value, "unit": unit}


def _lines(text: str) -> list[str] | None:
    """The lines typed, blank ones aside; None for none."""
    return [line.strip() for line in text.splitlines() if line.strip()] or None


async def settings_fields(
    db: AsyncSession,
    request: Request,
    beat: HeartbeatResponse | HeartbeatCreate | None,
    *,
    exclude_check_id: UUID | None = None,
    depends_on_help: str,
) -> dict[str, Any]:
    """What `heartbeat_settings_fields.html` draws: the settings of `beat`, or those a
    new heartbeat starts with. `exclude_check_id` is its own, which it cannot depend on."""
    limit = beat.max_run_seconds if beat else None
    max_run, max_run_unit = typed_span(limit) if limit else ("", "hours")
    return {
        "units": list(SPAN_UNITS),
        "schedule": {
            **schedule_fields(beat.schedule if beat else None),
            "preview_url": request.url_for("heartbeats.schedule_preview").path,
        },
        "period": _span(
            "period",
            "Runs every",
            (beat.period_seconds if beat else None) or _DAY,
            "How often the job runs",
        ),
        "grace": _span(
            "grace",
            "May be late by",
            beat.grace_seconds if beat else DEFAULT_GRACE_SECONDS,
            "Longer than the time the job takes varies by",
        ),
        "of_calls": {
            "max_run": {
                "name": "max_run",
                "label": "One run may take",
                "help": "Past it the check is down. For a job that calls /start",
                "value": max_run,
                "unit": max_run_unit,
                "required": False,
                "placeholder": "No limit",
            },
            "tell_unusual_runs": beat.tell_unusual_runs if beat else False,
            "must_contain": "\n".join((beat.must_contain if beat else None) or []),
            "must_not_contain": "\n".join(
                (beat.must_not_contain if beat else None) or []
            ),
        },
        "tags": ", ".join((beat.tags if beat else None) or []),
        "depends_on_check_id": beat.depends_on_check_id if beat else None,
        "depends_on_help": depends_on_help,
        "eligible_parent_checks": (
            await CheckDependencyCoreService.list_eligible_parent_rows(
                db, exclude_check_id=exclude_check_id
            )
        ),
    }


def settings_sent(form: dict[str, Any]) -> dict[str, Any]:
    """The settings the form holds, as a heartbeat's schemas take them.

    Raises:
        ValueError: A length of time is none.
    """
    if form["runs"] == EVERY:
        if form["period"] is None:
            raise ValueError("Say how often the job runs")
        when: dict[str, Any] = {"period_seconds": span_seconds(form, "period")}
    else:
        when = {"schedule": typed_schedule(form)}
    return {
        **when,
        "grace_seconds": span_seconds(form, "grace"),
        "tags": [tag.strip() for tag in form["tags"].split(",") if tag.strip()],
        "depends_on_check_id": form["depends_on_check_id"],
        "max_run_seconds": span_seconds(form, "max_run") if form["max_run"] else None,
        "tell_unusual_runs": form["tell_unusual_runs"],
        "must_contain": _lines(form["must_contain"]),
        "must_not_contain": _lines(form["must_not_contain"]),
    }
