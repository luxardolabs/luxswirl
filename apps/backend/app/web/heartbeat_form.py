"""The fields the forms of a heartbeat and of a heartbeat group post."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form, Query


@dataclass(kw_only=True)
class ScheduleFields:
    """The schedule as it is typed, for its preview."""

    runs: Annotated[str, Query()] = ""
    cron_line: Annotated[str, Query()] = ""
    calendar_lines: Annotated[str, Query()] = ""
    time_zone: Annotated[str, Query()] = ""

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)


@dataclass(kw_only=True)
class HeartbeatSettingsFields:
    """The settings of a heartbeat: its own, or what those of a group start out with."""

    runs: Annotated[str, Form()] = "every"
    period: Annotated[int | None, Form(ge=1, le=100_000)] = None
    period_unit: Annotated[str, Form()] = ""
    cron_line: Annotated[str, Form()] = ""
    calendar_lines: Annotated[str, Form()] = ""
    time_zone: Annotated[str, Form()] = ""
    grace: Annotated[int, Form(ge=1, le=100_000)]
    grace_unit: Annotated[str, Form()]
    max_run: Annotated[int | None, Form(ge=1, le=100_000)] = None
    max_run_unit: Annotated[str, Form()] = "hours"
    tell_unusual_runs: Annotated[bool, Form()] = False
    # One keyword a line.
    must_contain: Annotated[str, Form()] = ""
    must_not_contain: Annotated[str, Form()] = ""
    tags: Annotated[str, Form()] = ""
    depends_on_check_id: Annotated[UUID | None, Form()] = None
    description: Annotated[str, Form()] = ""

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)


@dataclass(kw_only=True)
class HeartbeatFields(HeartbeatSettingsFields):
    """The heartbeat form, making one or changing one."""

    display_name: Annotated[str, Form()]
    enabled: Annotated[bool, Form()] = False


@dataclass(kw_only=True)
class HeartbeatGroupFields(HeartbeatSettingsFields):
    """The heartbeat group form, making one or changing one."""

    name: Annotated[str, Form()]
    max_heartbeats: Annotated[int, Form(ge=1, le=100_000)]
