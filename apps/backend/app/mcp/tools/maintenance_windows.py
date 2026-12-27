"""Maintenance window tools: list, read, make, change, end and delete the windows while
which notifications are held.

Each wraps the call the matching /api/v1/admin/maintenance-windows route makes.
"""

from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.mcp.context import get_db
from app.mcp.formatting import json_response, text_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    body_schema,
    choice,
    page_args,
    principal,
)
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import parse_body, validate_uuid
from app.models.enum_model import MaintenanceWindowState
from app.schemas.maintenance_window_schema import (
    MaintenanceWindowCreate,
    MaintenanceWindowUpdate,
)
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)

_WINDOW_ID = {
    "window_id": {"type": "string", "description": "Maintenance window UUID"}
}
_BY_ID = {"type": "object", "properties": _WINDOW_ID, "required": ["window_id"]}

TOOLS: list[Tool] = [
    Tool(
        name="list_maintenance_windows",
        description=(
            "One page of maintenance windows: those open now, then those to come by "
            "when each opens next, then those over; covers_now says how many checks "
            "and agents each covers as the fleet is now."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "state": {
                    "type": "string",
                    "enum": [state.value for state in MaintenanceWindowState],
                    "description": "Only windows that stand so",
                },
            },
        },
    ),
    Tool(
        name="get_maintenance_window",
        description="One maintenance window: when it is open, and what it covers.",
        inputSchema=_BY_ID,
    ),
    Tool(
        name="create_maintenance_window",
        description=(
            "Hold the notifications about some checks and agents during planned work, "
            "while their results go on being stored. For tonight's patching of the "
            'hosts tagged hypervisor: name, tags ["hypervisor"], duration_minutes 240. '
            "It covers checks and agents by tags, agents (with every check they run) by "
            "agent_ids and checks by check_ids; include_dependents adds whatever "
            "depends on a covered check. It opens now unless starts_at says when, and "
            "takes ends_at or duration_minutes; kind weekly takes days, start_time, "
            "duration_minutes and time_zone. An outage that ends inside the window is "
            "never told; one that still goes on when it closes is told then. "
            "covers_now.checks in the answer is how many checks it covers: 0 means "
            "that the tags or ids match nothing."
        ),
        inputSchema=body_schema(MaintenanceWindowCreate),
    ),
    Tool(
        name="update_maintenance_window",
        description=(
            "Change a maintenance window, open or not: a field left out of `changes` is "
            "unchanged, and tags, agent_ids and check_ids are each replaced whole. To "
            "make an open one last longer, send a later ends_at."
        ),
        inputSchema=changes_schema(_WINDOW_ID, MaintenanceWindowUpdate),
    ),
    Tool(
        name="end_maintenance_window",
        description=(
            "Close an open maintenance window now, the work being done: an outage it "
            "held that still goes on is told within a minute. A weekly one opens again "
            "on its next day."
        ),
        inputSchema=_BY_ID,
    ),
    Tool(
        name="delete_maintenance_window",
        description=(
            "Delete a maintenance window: it holds nothing again, and what an open one "
            "held is told if it still goes on."
        ),
        inputSchema=_BY_ID,
        annotations=DESTRUCTIVE,
    ),
]


def _window_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("window_id"), "window_id")


async def handle_list_maintenance_windows(
    arguments: dict[str, Any],
) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await MaintenanceWindowCoreService.list_windows(
            get_db(),
            page=page,
            per_page=per_page,
            state=choice(arguments.get("state"), MaintenanceWindowState, "state"),
        )
    )


async def handle_get_maintenance_window(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await MaintenanceWindowCoreService.get_window(get_db(), _window_id(arguments))
    )


async def handle_create_maintenance_window(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await MaintenanceWindowCoreService.create_window(
            get_db(),
            parse_body(MaintenanceWindowCreate, arguments),
            principal().user.username,
        )
    )


async def handle_update_maintenance_window(
    arguments: dict[str, Any],
) -> list[TextContent]:
    window_id = _window_id(arguments)
    return json_response(
        await MaintenanceWindowCoreService.update_window(
            get_db(),
            window_id,
            changes_arg(MaintenanceWindowUpdate, arguments),
            principal().user.username,
        )
    )


async def handle_end_maintenance_window(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await MaintenanceWindowCoreService.end_window(
            get_db(), _window_id(arguments), principal().user.username
        )
    )


async def handle_delete_maintenance_window(
    arguments: dict[str, Any],
) -> list[TextContent]:
    await MaintenanceWindowCoreService.delete_window(
        get_db(), _window_id(arguments), principal().user.username
    )
    return text_response("Maintenance window deleted")


HANDLERS = {
    "list_maintenance_windows": handle_list_maintenance_windows,
    "get_maintenance_window": handle_get_maintenance_window,
    "create_maintenance_window": handle_create_maintenance_window,
    "update_maintenance_window": handle_update_maintenance_window,
    "end_maintenance_window": handle_end_maintenance_window,
    "delete_maintenance_window": handle_delete_maintenance_window,
}
