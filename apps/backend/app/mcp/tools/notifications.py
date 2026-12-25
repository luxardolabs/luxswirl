"""Notification tools: providers (where alerts send), their types, a test send, and
the log of every notification.

Each wraps the call the matching /api/v1/admin/notification-providers or
/notification-logs route makes, with the caller's role, so a viewer reads every
provider without its config and an editor without its secrets.
"""

from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.mcp.authorization import require_tool_scope
from app.mcp.context import get_db
from app.mcp.formatting import json_response, text_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    body_schema,
    choice,
    page_args,
    principal,
    text_arg,
)
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import parse_body, validate_optional_uuid, validate_uuid
from app.models.enum_model import NotificationProviderType, NotificationStatus
from app.schemas.admin_notification_schema import (
    AdminProviderCreate,
    AdminProviderUpdate,
)
from app.services.core.admin_notification_core_service import (
    AdminNotificationCoreService,
)

_PROVIDER_ID = {
    "provider_id": {"type": "string", "description": "Notification provider UUID"}
}

_CONFIG_HELP = (
    "The provider type's settings, by field name: list_notification_provider_types "
    "names each type's fields, which are required, and their defaults."
)


def _create_schema() -> dict[str, Any]:
    schema = body_schema(AdminProviderCreate)
    schema["properties"]["config"]["description"] = _CONFIG_HELP
    return schema


def _update_schema() -> dict[str, Any]:
    schema = changes_schema(_PROVIDER_ID, AdminProviderUpdate)
    schema["properties"]["changes"]["properties"]["config"]["description"] = (
        f"{_CONFIG_HELP} Replaces the stored config whole, so send every field. A "
        "secret sent as get_notification_provider shows it (***) keeps the stored "
        "one, unless the change sends it to another URL, host, port, security or Host header, or turns "
        "certificate checks off."
    )
    return schema


def _provider_tool(name: str, description: str) -> Tool:
    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": _PROVIDER_ID,
            "required": ["provider_id"],
        },
    )


TOOLS: list[Tool] = [
    Tool(
        name="list_notification_provider_types",
        description=(
            "Every kind of notification provider (email over SMTP, webhook, Home "
            "Assistant) with its config_schema: each config field's name, type, "
            "whether it is required, its default, its options and help; and, for one "
            "that posts JSON, example_payload: what the receiver gets when a check "
            "goes down. Call this before create_notification_provider."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="list_notification_providers",
        description=(
            "One page of notification providers: where alerts send. Their config "
            "holds credentials, so a viewer reads it as null."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "provider_type": {
                    "type": "string",
                    "enum": [t.value for t in NotificationProviderType],
                    "description": "Only providers of this type",
                },
            },
        },
    ),
    _provider_tool(
        "get_notification_provider",
        "One notification provider, its secrets shown as ***; its config is null for "
        "a viewer.",
    ),
    Tool(
        name="create_notification_provider",
        description=(
            "Create a notification provider, somewhere alerts can send. To set up "
            "notifications: create a provider, send it a test "
            "(test_notification_provider), then name its id in create_alert's "
            "notification_provider_ids. Nothing is sent until an alert uses it. For "
            "Gmail: provider_type email, and config hostname smtp.gmail.com, port "
            "587, security starttls, username and from_email the full address, "
            "password an app password (Google refuses the account's own), and "
            "to_email the recipient. An email provider sent without security uses "
            "STARTTLS; only `none` sends unencrypted."
        ),
        inputSchema=_create_schema(),
    ),
    Tool(
        name="update_notification_provider",
        description=(
            "Change a notification provider: a field left out of `changes` is "
            "unchanged, and a config sent replaces the stored one whole."
        ),
        inputSchema=_update_schema(),
        annotations=DESTRUCTIVE,
    ),
    _provider_tool(
        "enable_notification_provider",
        "Turn a notification provider on: alerts send through it again.",
    ),
    _provider_tool(
        "disable_notification_provider",
        "Turn a notification provider off: alerts send nothing through it.",
    ),
    Tool(
        name="test_notification_provider",
        description=(
            "Send a real test notification through a provider now, marked as a test "
            "(is_test in what it posts, [TEST] in an email's subject). Pass check_id "
            "to send that check's latest result, as an alert would, which needs "
            "checks:read too. Returns success, and when it is false, error says why "
            "(SMTP 535 is a refused username or password)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_PROVIDER_ID,
                "check_id": {
                    "type": "string",
                    "description": "Send this check's latest result",
                },
            },
            "required": ["provider_id"],
        },
    ),
    Tool(
        name="delete_notification_provider",
        description="Delete a notification provider: no alert sends through it again.",
        inputSchema={
            "type": "object",
            "properties": _PROVIDER_ID,
            "required": ["provider_id"],
        },
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="list_notification_logs",
        description=(
            "One page of the notifications alerts decided to send, newest first: the "
            "alert, provider and check, the status, `message` (what it said), and "
            "error_message when it was not sent. pending, sending and retrying are still on their way; sent "
            "arrived; failed gave up; rate_limited, deduplicated and suppressed were "
            "held back. A test send is not logged."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "status": {
                    "type": "string",
                    "enum": [s.value for s in NotificationStatus],
                    "description": "Only notifications with this status",
                },
                "alert_id": {
                    "type": "string",
                    "description": "Only this alert's notifications",
                },
                "notification_provider_id": {
                    "type": "string",
                    "description": "Only notifications to this provider",
                },
                "search": {
                    "type": "string",
                    "maxLength": 255,
                    "description": "Match the alert's, provider's or check's name",
                },
            },
        },
    ),
]


def _provider_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("provider_id"), "provider_id")


async def handle_list_provider_types(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(AdminNotificationCoreService.provider_types())


async def handle_list_providers(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    provider_type = choice(
        arguments.get("provider_type"), NotificationProviderType, "provider_type"
    )
    return json_response(
        await AdminNotificationCoreService.list_providers(
            get_db(),
            principal().user.role,
            page=page,
            per_page=per_page,
            provider_type=provider_type.value if provider_type else None,
        )
    )


async def handle_get_provider(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminNotificationCoreService.get_provider(
            get_db(), principal().user.role, _provider_id(arguments)
        )
    )


async def handle_create_provider(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminProviderCreate, arguments)
    return json_response(
        await AdminNotificationCoreService.create_provider(
            get_db(), principal().user.role, data
        )
    )


async def handle_update_provider(arguments: dict[str, Any]) -> list[TextContent]:
    provider_id = _provider_id(arguments)
    data = changes_arg(AdminProviderUpdate, arguments)
    return json_response(
        await AdminNotificationCoreService.update_provider(
            get_db(), principal().user.role, provider_id, data
        )
    )


async def _set_enabled(
    arguments: dict[str, Any], *, enabled: bool
) -> list[TextContent]:
    return json_response(
        await AdminNotificationCoreService.set_enabled(
            get_db(),
            principal().user.role,
            _provider_id(arguments),
            enabled=enabled,
        )
    )


async def handle_enable_provider(arguments: dict[str, Any]) -> list[TextContent]:
    return await _set_enabled(arguments, enabled=True)


async def handle_disable_provider(arguments: dict[str, Any]) -> list[TextContent]:
    return await _set_enabled(arguments, enabled=False)


async def handle_test_provider(arguments: dict[str, Any]) -> list[TextContent]:
    provider_id = _provider_id(arguments)
    check_id = validate_optional_uuid(arguments.get("check_id"), "check_id")
    # As on the route (`ScopedTestedCheck`): what it sends is the check's.
    if check_id is not None:
        require_tool_scope(principal(), "test_notification_provider", "checks:read")
    return json_response(
        await AdminNotificationCoreService.test_provider(provider_id, check_id)
    )


async def handle_delete_provider(arguments: dict[str, Any]) -> list[TextContent]:
    await AdminNotificationCoreService.delete_provider(
        get_db(), _provider_id(arguments)
    )
    return text_response("Notification provider deleted")


async def handle_list_logs(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminNotificationCoreService.list_logs(
            get_db(),
            principal().user.role,
            page=page,
            per_page=per_page,
            status=choice(arguments.get("status"), NotificationStatus, "status"),
            alert_id=validate_optional_uuid(arguments.get("alert_id"), "alert_id"),
            notification_provider_id=validate_optional_uuid(
                arguments.get("notification_provider_id"), "notification_provider_id"
            ),
            search=text_arg(arguments.get("search"), "search", max_length=255),
        )
    )


HANDLERS = {
    "list_notification_provider_types": handle_list_provider_types,
    "list_notification_providers": handle_list_providers,
    "get_notification_provider": handle_get_provider,
    "create_notification_provider": handle_create_provider,
    "update_notification_provider": handle_update_provider,
    "enable_notification_provider": handle_enable_provider,
    "disable_notification_provider": handle_disable_provider,
    "test_notification_provider": handle_test_provider,
    "delete_notification_provider": handle_delete_provider,
    "list_notification_logs": handle_list_logs,
}
