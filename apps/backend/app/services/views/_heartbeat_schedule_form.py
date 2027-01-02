"""The part of the heartbeat form that says when the job runs."""

from typing import Any

from app.core.display_settings import current_display_settings
from app.core.exceptions import ValidationException, value_error_message
from app.core.maintenance_schedule import time_zone_names
from app.models.enum_model import HeartbeatScheduleType
from app.schemas.heartbeat_schema import (
    HeartbeatSchedule,
    HeartbeatScheduleResponse,
)
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService

EVERY = "every"
_CHOICES = (
    (EVERY, "Every so often", "Counted from its last call"),
    (HeartbeatScheduleType.CRON.value, "By a cron line", "0 2 * * *"),
    (
        HeartbeatScheduleType.ON_CALENDAR.value,
        "By a systemd timer",
        "Its OnCalendar lines",
    ),
)


def typed_schedule(form: dict[str, Any]) -> dict[str, Any]:
    """The schedule the form holds, as its schema takes it."""
    cron = form["runs"] == HeartbeatScheduleType.CRON
    lines = form["cron_line" if cron else "calendar_lines"].splitlines()
    return {
        "type": form["runs"],
        "lines": [line for line in lines if line.strip()],
        "time_zone": form["time_zone"],
    }


def heartbeat_schedule_preview(form: dict[str, Any]) -> dict[str, Any]:
    """The next times of the schedule being typed, or why it cannot be saved. Nothing
    yet for a field that is still empty."""
    typed = typed_schedule(form)
    if form["runs"] in ("", EVERY) or not typed["lines"]:
        return {"times": [], "refused": None}
    try:
        found = AdminHeartbeatCoreService.preview_schedule(HeartbeatSchedule(**typed))
    except ValueError as e:
        return {"times": [], "refused": value_error_message(e)}
    except ValidationException as e:
        return {"times": [], "refused": e.message}
    return {"times": found.next_times, "refused": None}


def schedule_fields(
    schedule: HeartbeatSchedule | HeartbeatScheduleResponse | None,
) -> dict[str, Any]:
    """What the form draws of it: of `schedule`, or of a job that runs every so often."""
    text = "\n".join(schedule.lines) if schedule else ""
    cron = schedule is not None and schedule.type is HeartbeatScheduleType.CRON
    typed = {
        "runs": schedule.type.value if schedule else EVERY,
        "cron_line": text if cron else "",
        "calendar_lines": "" if cron else text,
        "time_zone": (
            schedule.time_zone if schedule else current_display_settings().timezone
        ),
    }
    return {
        **typed,
        "choices": [
            {"value": value, "label": label, "note": text}
            for value, label, text in _CHOICES
        ],
        "time_zones": time_zone_names(),
        "preview": heartbeat_schedule_preview(typed),
    }


def schedule_text(schedule: HeartbeatSchedule | HeartbeatScheduleResponse) -> str:
    """A stored schedule on one line."""
    return f"{'; '.join(schedule.lines)} ({schedule.time_zone})"
