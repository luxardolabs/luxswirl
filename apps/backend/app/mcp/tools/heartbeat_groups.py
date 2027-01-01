"""Heartbeat group tools: list, read, make, change, give a new key, revoke it, delete.

Each wraps the call the matching /api/v1/admin/heartbeat-groups route makes. A group's
key is a credential: an editor's token reads it, a viewer's does not.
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
    page_args,
    principal,
)
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import parse_body, validate_uuid
from app.schemas.heartbeat_group_schema import (
    HeartbeatGroupCreate,
    HeartbeatGroupUpdate,
)
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService

_WHAT_IT_IS = (
    "A heartbeat group gives the jobs of many machines one key: each job calls "
    "`<key>/<name>`, and a name the group has no heartbeat for is made on its first "
    "call when the call says `?create=1`, with the group's defaults."
)
_HOW_TO_CALL = (
    "`ping_path` is where on this server its jobs send a POST, with their name after "
    "it, so one line works on every host: `curl -fsS -X POST "
    '"https://<server><ping_path>/$(hostname)?create=1"`; `/start`, `/fail`, `/log` or '
    "`/<exit status>` go after the name. `$(hostname)` sets `$?` anew, so keep a job's "
    'status first: `ended=$?; curl ... "<ping_path>/$(hostname)/$ended?create=1"`. The '
    "call that makes a heartbeat may say in its query when that job runs "
    "(`period_seconds`, or one of `cron` and `on_calendar`, with `time_zone`; a "
    "`time_zone` alone moves the group's own schedule), `grace_seconds`, "
    "`max_run_seconds` and `tags` (some of the group's); the rest is the group's. The "
    "path holds the key, a credential."
)
_GROUP_ID = {
    "group_id": {"type": "string", "description": "The group's `id` (a UUID)"},
}
_ONE = {"type": "object", "properties": _GROUP_ID, "required": ["group_id"]}

TOOLS: list[Tool] = [
    Tool(
        name="list_heartbeat_groups",
        description=(
            "One page of heartbeat groups, by name, each with its defaults and how many "
            f"heartbeats it holds. {_WHAT_IT_IS}"
        ),
        inputSchema={"type": "object", "properties": {**PAGE_PROPERTIES}},
    ),
    Tool(
        name="get_heartbeat_group",
        description=(
            "One heartbeat group, with every heartbeat its key made, when and from what "
            f"address. {_HOW_TO_CALL} {_WHAT_IT_IS}"
        ),
        inputSchema=_ONE,
    ),
    Tool(
        name="create_heartbeat_group",
        description=(
            f"Make a heartbeat group and its key. {_WHAT_IT_IS} {_HOW_TO_CALL} Names "
            "are one of a kind among all heartbeats: with two groups on the same hosts, "
            "put the job in the name too, `$(hostname)-backup`."
        ),
        inputSchema=body_schema(HeartbeatGroupCreate),
    ),
    Tool(
        name="update_heartbeat_group",
        description=(
            "Change a heartbeat group: only the fields in `changes`, `defaults` replaced "
            "whole. The heartbeats it has stay as they are: change one with "
            "update_heartbeat."
        ),
        inputSchema=changes_schema(_GROUP_ID, HeartbeatGroupUpdate),
    ),
    Tool(
        name="replace_heartbeat_group_key",
        description=(
            "Give a heartbeat group a new key, for one that leaked or was revoked. The "
            "old one is refused at once, so every job of the group must be given the new "
            f"one before its next run, or its heartbeat goes down. {_HOW_TO_CALL}"
        ),
        annotations=DESTRUCTIVE,
        inputSchema=_ONE,
    ),
    Tool(
        name="revoke_heartbeat_group_key",
        description=(
            "Refuse a heartbeat group's key, with none in its place. Every job of the "
            "group stops being heard at once, so each of its heartbeats goes down as its "
            "next call is missed, unless the job calls the heartbeat's own address."
        ),
        annotations=DESTRUCTIVE,
        inputSchema=_ONE,
    ),
    Tool(
        name="delete_heartbeat_group",
        description=(
            "Delete a heartbeat group and its key, for good. Its heartbeats stay, with "
            "their history, each at an address of its own (get_heartbeat); the jobs that "
            "call them by the key are refused at once. delete_heartbeat deletes one."
        ),
        annotations=DESTRUCTIVE,
        inputSchema=_ONE,
    ),
]


def _id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("group_id"), "group_id")


async def handle_list_heartbeat_groups(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await HeartbeatGroupCoreService.list_groups(
            get_db(), principal().user.role, page=page, per_page=per_page
        )
    )


async def handle_get_heartbeat_group(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await HeartbeatGroupCoreService.get_group(
            get_db(), principal().user.role, _id(arguments)
        )
    )


async def handle_create_heartbeat_group(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(HeartbeatGroupCreate, arguments)
    return json_response(
        await HeartbeatGroupCoreService.create_group(
            get_db(), principal().user.role, data
        )
    )


async def handle_update_heartbeat_group(arguments: dict[str, Any]) -> list[TextContent]:
    group_id = _id(arguments)
    data = changes_arg(HeartbeatGroupUpdate, arguments)
    return json_response(
        await HeartbeatGroupCoreService.update_group(
            get_db(), principal().user.role, group_id, data
        )
    )


async def handle_replace_heartbeat_group_key(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await HeartbeatGroupCoreService.replace_key(
            get_db(), principal().user.role, _id(arguments)
        )
    )


async def handle_revoke_heartbeat_group_key(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await HeartbeatGroupCoreService.revoke_key(
            get_db(), principal().user.role, _id(arguments)
        )
    )


async def handle_delete_heartbeat_group(arguments: dict[str, Any]) -> list[TextContent]:
    group_id = _id(arguments)
    kept = await HeartbeatGroupCoreService.delete_group(get_db(), group_id)
    return json_response({"deleted": str(group_id), "heartbeats_kept": kept})


HANDLERS = {
    "list_heartbeat_groups": handle_list_heartbeat_groups,
    "get_heartbeat_group": handle_get_heartbeat_group,
    "create_heartbeat_group": handle_create_heartbeat_group,
    "update_heartbeat_group": handle_update_heartbeat_group,
    "replace_heartbeat_group_key": handle_replace_heartbeat_group_key,
    "revoke_heartbeat_group_key": handle_revoke_heartbeat_group_key,
    "delete_heartbeat_group": handle_delete_heartbeat_group,
}
