"""Registration key tools: list, read, create, revoke.

An admin's alone. Each wraps the call the matching /api/v1/admin/registration-keys
route makes. A key's plaintext is in the answer that creates it and nowhere again.
The argument is `registration_id`, not `key_id`: the audit log hides whatever sits
under a name that reads as a secret's, and it must say which key was revoked.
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
    page_args,
    principal,
)
from app.mcp.validators import MCPValidationError, parse_body, validate_uuid
from app.schemas.admin_registration_key_schema import (
    AdminRegistrationKeyCreate,
    AdminRegistrationKeyRevoke,
)
from app.services.core.admin_registration_key_core_service import (
    AdminRegistrationKeyCoreService,
)

_WHAT_IT_IS = (
    "A registration key is for LuxSwirl's own monitoring agents, the programs that "
    "run the checks: one presents it to register with this server. It is not an API "
    "token, and does not sign anyone in to MCP or the admin API."
)
_REGISTRATION_ID = {
    "registration_id": {
        "type": "string",
        "description": (
            "The key's `id` (a UUID) as list_registration_keys gives it, never the "
            "key itself"
        ),
    }
}


def _revoke_schema() -> dict[str, Any]:
    body = body_schema(AdminRegistrationKeyRevoke)
    return {
        **body,
        "properties": {**_REGISTRATION_ID, **body["properties"]},
        "required": ["registration_id"],
    }


TOOLS: list[Tool] = [
    Tool(
        name="list_registration_keys",
        description=(
            f"One page of registration keys, newest first, without the keys "
            f"themselves; revoked ones only with include_revoked. {_WHAT_IT_IS}"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "include_revoked": {
                    "type": "boolean",
                    "description": "Revoked keys too. Defaults to false.",
                },
            },
        },
    ),
    Tool(
        name="get_registration_key",
        description=(
            f"One registration key: its name, use and state, without the key itself. "
            f"{_WHAT_IT_IS}"
        ),
        inputSchema={
            "type": "object",
            "properties": _REGISTRATION_ID,
            "required": ["registration_id"],
        },
    ),
    Tool(
        name="create_registration_key",
        description=(
            f"Create a registration key. Its plaintext `key` is in this answer and "
            f"nowhere again: give it to the agent as LUXSWIRL_AUTH_KEY. {_WHAT_IT_IS}"
        ),
        inputSchema=body_schema(AdminRegistrationKeyCreate),
    ),
    Tool(
        name="revoke_registration_key",
        description=(
            f"Revoke a registration key for good: no agent registers, or recovers its "
            f"own key, with it again. Agents already approved keep running. "
            f"{_WHAT_IT_IS}"
        ),
        annotations=DESTRUCTIVE,
        inputSchema=_revoke_schema(),
    ),
]


def _id(arguments: dict[str, Any]) -> UUID:
    """The key's id; a value that is none is not repeated, since it can be the key."""
    try:
        return validate_uuid(arguments.get("registration_id"), "registration_id")
    except MCPValidationError:
        raise MCPValidationError(
            "registration_id must be the key's id (a UUID), never the key itself"
        ) from None


async def handle_list_registration_keys(
    arguments: dict[str, Any],
) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminRegistrationKeyCoreService.list_keys(
            get_db(),
            page=page,
            per_page=per_page,
            include_revoked=bool_arg(
                arguments.get("include_revoked"), "include_revoked", default=False
            ),
        )
    )


async def handle_get_registration_key(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminRegistrationKeyCoreService.get_key(get_db(), _id(arguments))
    )


async def handle_create_registration_key(
    arguments: dict[str, Any],
) -> list[TextContent]:
    data = parse_body(AdminRegistrationKeyCreate, arguments)
    return json_response(
        await AdminRegistrationKeyCoreService.create_key(
            get_db(), principal().user.username, data
        )
    )


async def handle_revoke_registration_key(
    arguments: dict[str, Any],
) -> list[TextContent]:
    key_id = _id(arguments)
    data = parse_body(
        AdminRegistrationKeyRevoke,
        {k: v for k, v in arguments.items() if k != "registration_id"},
    )
    return json_response(
        await AdminRegistrationKeyCoreService.revoke_key(
            get_db(), principal().user.username, key_id, data
        )
    )


HANDLERS = {
    "list_registration_keys": handle_list_registration_keys,
    "get_registration_key": handle_get_registration_key,
    "create_registration_key": handle_create_registration_key,
    "revoke_registration_key": handle_revoke_registration_key,
}
