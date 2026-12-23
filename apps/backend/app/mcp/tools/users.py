"""User tools: list, read, create, edit, delete, reset a password, unlock.

An admin's alone. Each wraps the call the matching /api/v1/admin/users route makes,
so the core re-reads that the caller is an active admin before every change, and
keeps its own rules: the password policy, the last active admin, no deleting your
own account, a reset ending the user's sessions and API tokens.
"""

from typing import Any

from mcp.types import TextContent, Tool

from app.core import rate_limit
from app.mcp.context import get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    ToolError,
    body_schema,
    bool_arg,
    choice,
    page_args,
    principal,
    text_arg,
)
from app.mcp.validators import MCPValidationError, parse_body, validate_uuid
from app.models.enum_model import UserRole
from app.schemas.admin_user_schema import (
    AdminPasswordReset,
    AdminUserCreate,
    AdminUserUpdate,
)
from app.services.core.admin_user_core_service import AdminUserCoreService

_USER_ID = {"user_id": {"type": "string", "description": "User UUID"}}
# The per-token password reset limit's name for this surface.
_RESET_SURFACE = "mcp-password-reset"


def _update_schema() -> dict[str, Any]:
    """`changes` is the route's body; the definitions it refers to sit at the root,
    where its `#/$defs/...` references look for them."""
    changes = body_schema(AdminUserUpdate)
    definitions = changes.pop("$defs", {})
    return {
        "type": "object",
        "properties": {**_USER_ID, "changes": changes},
        "required": ["user_id", "changes"],
        "$defs": definitions,
    }


def _reset_schema() -> dict[str, Any]:
    body = body_schema(AdminPasswordReset)
    return {
        **body,
        "properties": {**_USER_ID, **body["properties"]},
        "required": ["user_id", *body["required"]],
    }


TOOLS: list[Tool] = [
    Tool(
        name="list_users",
        description=(
            "One page of the people who can sign in to LuxSwirl, filtered by role, "
            "active or a name search. Returns each user's id, username, role and "
            "state, never a password."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "role": {
                    "type": "string",
                    "enum": [r.value for r in UserRole],
                    "description": "Only users of this role",
                },
                "is_active": {
                    "type": "boolean",
                    "description": "Only active users (true) or inactive ones (false)",
                },
                "search": {
                    "type": "string",
                    "maxLength": 255,
                    "description": "Match the username or full name",
                },
            },
        },
    ),
    Tool(
        name="get_user",
        description="One user: username, role, state and sign-in times.",
        inputSchema={
            "type": "object",
            "properties": _USER_ID,
            "required": ["user_id"],
        },
    ),
    Tool(
        name="create_user",
        description=(
            "Create a user: the same body as POST /api/v1/admin/users. The password "
            "must meet the password policy, and unless must_change_password is false "
            "the user changes it at first sign-in."
        ),
        inputSchema=body_schema(AdminUserCreate),
    ),
    Tool(
        name="update_user",
        description=(
            "Change a user: `changes` is the same body as PATCH "
            "/api/v1/admin/users/{id}, and a field left out is unchanged. A role "
            "change signs the user out; is_active false also ends their API tokens. "
            "The last active admin cannot be demoted or turned off."
        ),
        inputSchema=_update_schema(),
    ),
    Tool(
        name="delete_user",
        description=(
            "Delete a user for good, with their sessions and API tokens. Your own "
            "account and the last active admin cannot be deleted; to stop a user "
            "signing in and keep the account, set is_active false with update_user."
        ),
        annotations=DESTRUCTIVE,
        inputSchema={
            "type": "object",
            "properties": _USER_ID,
            "required": ["user_id"],
        },
    ),
    Tool(
        name="reset_user_password",
        description=(
            "Set a user's password. Their old password, every session and every API "
            "token stop working now, this one included when the user is you. Unless "
            "must_change is false they change the new password at next sign-in."
        ),
        annotations=DESTRUCTIVE,
        inputSchema=_reset_schema(),
    ),
    Tool(
        name="unlock_user",
        description=(
            "Clear a user's failed sign-ins and the lock they caused, so they can "
            "sign in again with the password they have."
        ),
        inputSchema={
            "type": "object",
            "properties": _USER_ID,
            "required": ["user_id"],
        },
    ),
]


async def handle_list_users(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    active = arguments.get("is_active")
    return json_response(
        await AdminUserCoreService.list_users(
            get_db(),
            page=page,
            per_page=per_page,
            role=choice(arguments.get("role"), UserRole, "role"),
            is_active=(
                None if active is None else bool_arg(active, "is_active", default=True)
            ),
            search=text_arg(arguments.get("search"), "search", max_length=255),
        )
    )


async def handle_get_user(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminUserCoreService.get_user(
            get_db(), validate_uuid(arguments.get("user_id"), "user_id")
        )
    )


async def handle_create_user(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminUserCreate, arguments)
    caller = principal().user
    return json_response(
        await AdminUserCoreService.create_user(
            get_db(), caller.id, caller.username, data
        )
    )


async def handle_update_user(arguments: dict[str, Any]) -> list[TextContent]:
    user_id = validate_uuid(arguments.get("user_id"), "user_id")
    changes = arguments.get("changes")
    if not isinstance(changes, dict):
        raise MCPValidationError("changes is required: an object of the fields to set")
    data = parse_body(AdminUserUpdate, changes)
    return json_response(
        await AdminUserCoreService.update_user(
            get_db(), principal().user.id, user_id, data
        )
    )


async def handle_delete_user(arguments: dict[str, Any]) -> list[TextContent]:
    user_id = validate_uuid(arguments.get("user_id"), "user_id")
    await AdminUserCoreService.delete_user(get_db(), principal().user.id, user_id)
    return json_response({"id": user_id, "deleted": True})


async def handle_reset_user_password(arguments: dict[str, Any]) -> list[TextContent]:
    user_id = validate_uuid(arguments.get("user_id"), "user_id")
    data = parse_body(
        AdminPasswordReset, {k: v for k, v in arguments.items() if k != "user_id"}
    )
    # The route's own limit, which its decorator holds there.
    retry_after = rate_limit.mcp_password_resets.retry_after(
        _RESET_SURFACE, str(principal().token_id)
    )
    if retry_after is not None:
        raise ToolError(
            "Too many password resets for this API token; try again in "
            f"{retry_after} seconds"
        )
    return json_response(
        await AdminUserCoreService.reset_password(
            get_db(), principal().user.id, user_id, data
        )
    )


async def handle_unlock_user(arguments: dict[str, Any]) -> list[TextContent]:
    user_id = validate_uuid(arguments.get("user_id"), "user_id")
    return json_response(
        await AdminUserCoreService.unlock_user(get_db(), principal().user.id, user_id)
    )


HANDLERS = {
    "list_users": handle_list_users,
    "get_user": handle_get_user,
    "create_user": handle_create_user,
    "update_user": handle_update_user,
    "delete_user": handle_delete_user,
    "reset_user_password": handle_reset_user_password,
    "unlock_user": handle_unlock_user,
}
