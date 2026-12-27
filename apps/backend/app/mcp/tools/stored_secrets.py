"""Stored secret tools: list, read, make, change, delete.

Each wraps the call the matching /api/v1/admin/secrets route makes. No answer holds a
value, and the audit log hides `secret_value` wherever it sits.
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
from app.schemas.stored_secret_schema import StoredSecretCreate, StoredSecretUpdate
from app.services.core.stored_secret_core_service import StoredSecretCoreService

_WHAT_IT_IS = (
    "A secret is a credential kept once, which a check refers to as {{secret:name}} "
    "instead of holding it: in a header (`Authorization: Bearer {{secret:name}}`) or the "
    "body of an http or json check, or as the password of a mysql or postgres check's "
    "connection_string. A synthetic check names it in script_secrets. It goes only to "
    "the agents and the addresses it names, and to an agent that runs synthetic checks "
    "only with allow_scripts on."
)
# Named so that the audit log, which hides what sits under a secret's name, says which.
_ENTRY_ID = {
    "entry_id": {
        "type": "string",
        "description": "The secret's `id` (a UUID) as list_secrets gives it",
    }
}
_BY_ID = {"type": "object", "properties": _ENTRY_ID, "required": ["entry_id"]}
_ITS_VALUE = (
    "Whatever is sent here stays in this conversation: a person can set the value on "
    "the web instead, under Settings > Secrets."
)

TOOLS: list[Tool] = [
    Tool(
        name="list_secrets",
        description=f"One page of secrets by name, without their values. {_WHAT_IT_IS}",
        inputSchema={"type": "object", "properties": PAGE_PROPERTIES},
    ),
    Tool(
        name="get_secret",
        description=(
            "One secret: its addresses, its agents and how many checks refer to it, "
            f"without its value. {_WHAT_IT_IS}"
        ),
        inputSchema=_BY_ID,
    ),
    Tool(
        name="create_secret",
        description=f"Keep a new secret. {_WHAT_IT_IS} No answer holds its value. {_ITS_VALUE}",
        inputSchema=body_schema(StoredSecretCreate),
    ),
    Tool(
        name="update_secret",
        description=(
            "Change a secret, or give it a new value, which its checks use from their "
            f"agent's next heartbeat. {_WHAT_IT_IS} {_ITS_VALUE}"
        ),
        annotations=DESTRUCTIVE,
        inputSchema=changes_schema(_ENTRY_ID, StoredSecretUpdate),
    ),
    Tool(
        name="delete_secret",
        description="Delete a secret for good. One a check refers to is refused.",
        annotations=DESTRUCTIVE,
        inputSchema=_BY_ID,
    ),
]


def _id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("entry_id"), "entry_id")


async def handle_list_secrets(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await StoredSecretCoreService.list_secrets(
            get_db(), page=page, per_page=per_page
        )
    )


async def handle_get_secret(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await StoredSecretCoreService.get_secret(get_db(), _id(arguments))
    )


async def handle_create_secret(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(StoredSecretCreate, arguments)
    return json_response(
        await StoredSecretCoreService.create_secret(
            get_db(), principal().user.username, data
        )
    )


async def handle_update_secret(arguments: dict[str, Any]) -> list[TextContent]:
    data = changes_arg(StoredSecretUpdate, arguments)
    return json_response(
        await StoredSecretCoreService.update_secret(
            get_db(), principal().user.username, _id(arguments), data
        )
    )


async def handle_delete_secret(arguments: dict[str, Any]) -> list[TextContent]:
    secret_id = _id(arguments)
    await StoredSecretCoreService.delete_secret(
        get_db(), principal().user.username, secret_id
    )
    return json_response({"deleted": str(secret_id)})


HANDLERS = {
    "list_secrets": handle_list_secrets,
    "get_secret": handle_get_secret,
    "create_secret": handle_create_secret,
    "update_secret": handle_update_secret,
    "delete_secret": handle_delete_secret,
}
