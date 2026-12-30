"""Heartbeat tools: list, read, make, change, give a new address, delete.

Each wraps the call the matching /api/v1/admin/heartbeats route makes. The address a
job calls is a credential: an editor's token reads it, a viewer's does not.
"""

from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.mcp.context import get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    body_schema,
    bool_arg,
    choice,
    page_args,
    principal,
    text_arg,
)
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import parse_body, validate_uuid
from app.models.enum_model import CheckHealthStatus
from app.schemas.heartbeat_schema import (
    HeartbeatCreate,
    HeartbeatSchedule,
    HeartbeatUpdate,
)
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService

_WHAT_IT_IS = (
    "A heartbeat watches a job that LuxSwirl cannot look at, such as a backup or a "
    "cron job: the job sends a POST to an address of its own when it ends, and the "
    "check goes down when no call comes within its period and grace."
)
_WHEN_IT_RUNS = (
    "A job that a cron line or a systemd timer starts is best given that same "
    "`schedule`, with the time zone of its machine (`timedatectl` says it there): then a "
    "run by hand never moves the next deadline, nor does a clock change. "
    "preview_heartbeat_schedule shows what a line means. `period_seconds` is for one that "
    "runs a while after its last run."
)
_HOW_TO_CALL = (
    "`ping_path` is where the job sends its POST on this server, after the server's "
    'own address: `curl -fsS -X POST "https://<server><ping_path>"`, and '
    "`<ping_path>/fail` when the job failed. The other calls a job can make: "
    "`<ping_path>/start` as it begins, so its run time is known and a run that hangs "
    "is told of (`max_run_seconds`); `<ping_path>/$?`, its exit status, in place of "
    "the first two; `<ping_path>/log` for a note. `?rid=<uuid>` on a start and its "
    "end keeps runs that overlap apart. What is sent as the body is kept. The path is a "
    "credential, and a GET does nothing."
)
_CHECK_ID = {
    "check_id": {
        "type": "string",
        "description": (
            "The heartbeat's `id` (a UUID). get_check_results, get_check_history, "
            "get_check_summary and the alert tools take it as any check's"
        ),
    }
}
_ONE = {"type": "object", "properties": _CHECK_ID, "required": ["check_id"]}

TOOLS: list[Tool] = [
    Tool(
        name="list_heartbeats",
        description=(
            f"One page of heartbeats, by name, each with its health, its last call and "
            f"when the next is missed; `late` is up, due and within its grace. list_checks leaves them out. {_WHAT_IT_IS}"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "tag": {"type": "string", "description": "Only those with this tag"},
                "search": {"type": "string", "description": "Part of the name"},
                "status": {
                    "type": "string",
                    "enum": [status.value for status in CheckHealthStatus],
                },
                "enabled_only": {"type": "boolean"},
            },
        },
    ),
    Tool(
        name="get_heartbeat",
        description=f"One heartbeat. {_HOW_TO_CALL} {_WHAT_IT_IS}",
        inputSchema=_ONE,
    ),
    Tool(
        name="create_heartbeat",
        description=(
            f"Make a heartbeat, then have the job call it. {_WHAT_IT_IS} "
            f"{_WHEN_IT_RUNS} {_HOW_TO_CALL} Name a check of the job's host in "
            "depends_on_check_id (its ping, say), and a host that is down sends its own "
            "alert and not one for each of its jobs. An alert that covers every check "
            "covers it too; put any "
            "other on it with set_alert_checks."
        ),
        inputSchema=body_schema(HeartbeatCreate),
    ),
    Tool(
        name="update_heartbeat",
        description=(
            "Change a heartbeat: only the fields in `changes`. Its address stays. A new "
            "period, schedule, grace or run limit never brings it down by itself. A period "
            f"ends a schedule, and a schedule a period. {_WHEN_IT_RUNS} "
            "`depends_on_check_id` names the check it depends on, null for none; no check "
            "depends on a heartbeat."
        ),
        inputSchema=changes_schema(_CHECK_ID, HeartbeatUpdate),
    ),
    Tool(
        name="preview_heartbeat_schedule",
        description=(
            "The next five times of a cron line or of OnCalendar lines that no heartbeat "
            "has yet, or why they cannot be read. It saves nothing: compare the times "
            "with what the job's machine says (`systemctl list-timers`) before you save."
        ),
        inputSchema=body_schema(HeartbeatSchedule),
    ),
    Tool(
        name="export_heartbeat",
        description=(
            "A heartbeat's settings as create_heartbeat takes them, here or on another "
            "server; never its address, since each new heartbeat has its own. A check it "
            "depends on is named by its id here: give another server's own, or null."
        ),
        inputSchema=_ONE,
    ),
    Tool(
        name="replace_heartbeat_address",
        description=(
            "Give a heartbeat a new address, for one that leaked. The old one is "
            "refused at once, so the job must be given the new one or the heartbeat "
            f"goes down. {_HOW_TO_CALL}"
        ),
        annotations=DESTRUCTIVE,
        inputSchema=_ONE,
    ),
    Tool(
        name="delete_heartbeat",
        description="Delete a heartbeat and every result of it, for good.",
        annotations=DESTRUCTIVE,
        inputSchema=_ONE,
    ),
]


def _id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("check_id"), "check_id")


async def handle_list_heartbeats(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminHeartbeatCoreService.list_heartbeats(
            get_db(),
            principal().user.role,
            page=page,
            per_page=per_page,
            tag=text_arg(arguments.get("tag"), "tag", max_length=100),
            search=text_arg(arguments.get("search"), "search", max_length=255),
            status=choice(arguments.get("status"), CheckHealthStatus, "status"),
            enabled_only=bool_arg(
                arguments.get("enabled_only"), "enabled_only", default=False
            ),
        )
    )


async def handle_get_heartbeat(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminHeartbeatCoreService.get_heartbeat(
            get_db(), principal().user.role, _id(arguments)
        )
    )


async def handle_create_heartbeat(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(HeartbeatCreate, arguments)
    return json_response(
        await AdminHeartbeatCoreService.create_heartbeat(
            get_db(), principal().user.role, data
        )
    )


async def handle_update_heartbeat(arguments: dict[str, Any]) -> list[TextContent]:
    check_id = _id(arguments)
    data = changes_arg(HeartbeatUpdate, arguments)
    return json_response(
        await AdminHeartbeatCoreService.update_heartbeat(
            get_db(), principal().user.role, check_id, data
        )
    )


async def handle_preview_heartbeat_schedule(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        AdminHeartbeatCoreService.preview_schedule(
            parse_body(HeartbeatSchedule, arguments)
        )
    )


async def handle_export_heartbeat(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminHeartbeatCoreService.export_heartbeat(
            get_db(), principal().user.role, _id(arguments)
        )
    )


async def handle_replace_heartbeat_address(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await AdminHeartbeatCoreService.replace_address(
            get_db(), principal().user.role, _id(arguments)
        )
    )


async def handle_delete_heartbeat(arguments: dict[str, Any]) -> list[TextContent]:
    check_id = _id(arguments)
    await AdminHeartbeatCoreService.delete_heartbeat(get_db(), check_id)
    return json_response({"deleted": str(check_id)})


HANDLERS = {
    "list_heartbeats": handle_list_heartbeats,
    "get_heartbeat": handle_get_heartbeat,
    "create_heartbeat": handle_create_heartbeat,
    "update_heartbeat": handle_update_heartbeat,
    "preview_heartbeat_schedule": handle_preview_heartbeat_schedule,
    "export_heartbeat": handle_export_heartbeat,
    "replace_heartbeat_address": handle_replace_heartbeat_address,
    "delete_heartbeat": handle_delete_heartbeat,
}
