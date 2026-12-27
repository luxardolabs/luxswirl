"""Shared script tools: list, read, make, change, delete.

Each wraps the call the matching /api/v1/admin/scripts route makes. The audit log keeps
the size of `script_code` alone.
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
from app.schemas.shared_script_schema import SharedScriptCreate, SharedScriptUpdate
from app.services.core.shared_script_core_service import SharedScriptCoreService

_WHAT_IT_IS = (
    "A shared script is one synthetic script that several checks run: a check names it "
    "as script_ref in place of its own script_code, and says what differs in its target "
    "and its script_params."
)
_SCRIPT_ID = {
    "script_id": {
        "type": "string",
        "description": "The script's `id` (a UUID) as list_scripts gives it",
    }
}
_BY_ID = {"type": "object", "properties": _SCRIPT_ID, "required": ["script_id"]}

TOOLS: list[Tool] = [
    Tool(
        name="list_scripts",
        description=(
            "One page of shared scripts by name, each with its code and how many checks "
            f"and agents run it. {_WHAT_IT_IS}"
        ),
        inputSchema={"type": "object", "properties": PAGE_PROPERTIES},
    ),
    Tool(
        name="get_script",
        description=(
            f"One shared script, with how many checks and agents run it. {_WHAT_IT_IS}"
        ),
        inputSchema=_BY_ID,
    ),
    Tool(
        name="create_script",
        description=(
            f"Keep a new shared script. {_WHAT_IT_IS} Then name it on checks with "
            "update_check, or on many with bulk_update_checks."
        ),
        inputSchema=body_schema(SharedScriptCreate),
    ),
    Tool(
        name="update_script",
        description=(
            "Change a shared script. New code runs in every check that names it, on "
            "every agent that runs one, from its next heartbeat: get_script says how "
            "many that is. Try it on one check first, as its own script_code."
        ),
        annotations=DESTRUCTIVE,
        inputSchema=changes_schema(_SCRIPT_ID, SharedScriptUpdate),
    ),
    Tool(
        name="delete_script",
        description="Delete a shared script for good. One a check runs is refused.",
        annotations=DESTRUCTIVE,
        inputSchema=_BY_ID,
    ),
]


def _id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("script_id"), "script_id")


async def handle_list_scripts(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await SharedScriptCoreService.list_scripts(
            get_db(), page=page, per_page=per_page
        )
    )


async def handle_get_script(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await SharedScriptCoreService.get_script(get_db(), _id(arguments))
    )


async def handle_create_script(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(SharedScriptCreate, arguments)
    return json_response(
        await SharedScriptCoreService.create_script(
            get_db(),
            principal().user.username,
            data,
            actor_is_admin=principal().actor_is_admin,
        )
    )


async def handle_update_script(arguments: dict[str, Any]) -> list[TextContent]:
    data = changes_arg(SharedScriptUpdate, arguments)
    return json_response(
        await SharedScriptCoreService.update_script(
            get_db(),
            principal().user.username,
            _id(arguments),
            data,
            actor_is_admin=principal().actor_is_admin,
        )
    )


async def handle_delete_script(arguments: dict[str, Any]) -> list[TextContent]:
    script_id = _id(arguments)
    await SharedScriptCoreService.delete_script(
        get_db(), script_id, actor_is_admin=principal().actor_is_admin
    )
    return json_response({"deleted": str(script_id)})


HANDLERS = {
    "list_scripts": handle_list_scripts,
    "get_script": handle_get_script,
    "create_script": handle_create_script,
    "update_script": handle_update_script,
    "delete_script": handle_delete_script,
}
