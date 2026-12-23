"""Alert tools: list, read, create, change and delete alert rules, the providers and
checks each is mapped to, and a snooze of one on a check.

Each wraps the call the matching /api/v1/admin/alerts route makes; attaching or
detaching a synthetic check stays an admin's, by the core service's own rule.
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
    page_args,
    principal,
)
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import (
    MCPValidationError,
    parse_body,
    validate_int_range,
    validate_uuid,
)
from app.schemas.admin_alert_schema import (
    MAX_CHECKS,
    MAX_PROVIDERS,
    AdminAlertChecks,
    AdminAlertCreate,
    AdminAlertProviders,
    AdminAlertUpdate,
)
from app.schemas.alert_trigger_config_schema import trigger_config_json_schema
from app.services.core.admin_alert_core_service import AdminAlertCoreService

_ALERT_ID = {"alert_id": {"type": "string", "description": "Alert UUID"}}
_ALERT_AND_CHECK = {
    **_ALERT_ID,
    "check_id": {"type": "string", "description": "Check UUID"},
}

# What an alert's texts may name, as the providers substitute them.
_TEMPLATE_HELP = (
    "May hold {{NAME}} (the check), {{HOSTNAME_OR_URL}}, {{STATUS}}, {{TYPE}}, "
    "{{LATENCY}}, {{HTTP_STATUS}}, {{AGENT}}, {{TIMESTAMP}}, {{ERROR_MESSAGE}}, "
    "{{DETAIL}} and {{ALERT}}. The provider's own text if left out."
)


def _with_alert_help(schema: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """`schema`, whose alert fields are `body`'s, saying what each trigger type's
    trigger_config takes and what the message templates may name."""
    config = trigger_config_json_schema()
    schema["$defs"] = {**schema.get("$defs", {}), **config.pop("$defs")}
    fields = body["properties"]
    fields["trigger_config"] = config
    for name in ("custom_subject", "custom_message"):
        fields[name]["description"] = _TEMPLATE_HELP
    return schema


def _create_schema() -> dict[str, Any]:
    schema = body_schema(AdminAlertCreate)
    schema["properties"]["is_global"]["description"] = (
        "true: covers every check, those that exist and those made later, narrowed "
        "by trigger_config.check_filters when it has them; it takes no check_ids. "
        "false: covers the checks in check_ids alone. Fixed once created."
    )
    return _with_alert_help(schema, schema)


def _update_schema() -> dict[str, Any]:
    schema = changes_schema(_ALERT_ID, AdminAlertUpdate)
    changes = schema["properties"]["changes"]
    # Fixed when the alert is created: the admin API refuses it in a change.
    del changes["properties"]["is_global"]
    return _with_alert_help(schema, changes)


def _ids(description: str, most: int) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "format": "uuid"},
        "maxItems": most,
        "description": description,
    }


def _optional_bool(value: Any, field_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise MCPValidationError(f"{field_name} must be true or false")
    return value


TOOLS: list[Tool] = [
    Tool(
        name="list_alerts",
        description="One page of alert rules: their trigger, providers and checks.",
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "is_enabled": {
                    "type": "boolean",
                    "description": "Only enabled (or not)",
                },
                "is_global": {
                    "type": "boolean",
                    "description": "Only global alerts (or not)",
                },
            },
        },
    ),
    Tool(
        name="get_alert",
        description="One alert rule, with its notification provider and check ids.",
        inputSchema={
            "type": "object",
            "properties": {"alert_id": {"type": "string", "description": "Alert UUID"}},
            "required": ["alert_id"],
        },
    ),
    Tool(
        name="create_alert",
        description=(
            "Create an alert rule: when trigger_type's condition holds for a check it "
            "watches, it notifies every provider in notification_provider_ids "
            "(list_notification_providers has their ids; an alert with none notifies "
            "no one). To be told when anything goes down and when it comes back, one "
            "alert is enough: is_global true, trigger_type status_change, "
            'trigger_config {"on_status": ["error"], "consecutive_failures": 3}. '
            "Narrow a global alert with trigger_config.check_filters (agent_ids, "
            "check_types, check_names, tags), or send is_global false and check_ids. "
            "A check already down when the alert is made is told of at its next "
            "failed result. The other triggers: "
            "threshold (latency), ssl_cert_expiry, no_data (a check stopped "
            "reporting) and agent_offline; repeated_failure is status_change by "
            "another name. A synthetic check in check_ids is an admin's to attach."
        ),
        inputSchema=_create_schema(),
    ),
    Tool(
        name="update_alert",
        description=(
            "Change an alert rule: a field left out of `changes` is unchanged. "
            "trigger_config is replaced whole, and a new trigger_type needs its own. "
            "Its providers and checks are set_alert_providers' and set_alert_checks'."
        ),
        inputSchema=_update_schema(),
    ),
    Tool(
        name="enable_alert",
        description="Turn an alert rule on.",
        inputSchema={
            "type": "object",
            "properties": _ALERT_ID,
            "required": ["alert_id"],
        },
    ),
    Tool(
        name="disable_alert",
        description="Turn an alert rule off: it notifies no one until enabled.",
        inputSchema={
            "type": "object",
            "properties": _ALERT_ID,
            "required": ["alert_id"],
        },
    ),
    Tool(
        name="delete_alert",
        description="Delete an alert rule: it notifies no one again.",
        inputSchema={
            "type": "object",
            "properties": _ALERT_ID,
            "required": ["alert_id"],
        },
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="set_alert_providers",
        description=(
            "Make exactly these notification providers the ones an alert notifies: "
            "any other is detached, and an empty list detaches all. Returns how many "
            "were added and removed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_ALERT_ID,
                "notification_provider_ids": _ids(
                    "The whole set of notification provider UUIDs", MAX_PROVIDERS
                ),
            },
            "required": ["alert_id", "notification_provider_ids"],
        },
    ),
    Tool(
        name="set_alert_checks",
        description=(
            "Make exactly these checks the ones an alert watches: any other is "
            "detached, and an empty list detaches all. A global alert takes none: it "
            "covers every check its check_filters match. Attaching or detaching a "
            "synthetic "
            "check is an admin's. Returns how many were added and removed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_ALERT_ID,
                "check_ids": _ids("The whole set of check UUIDs", MAX_CHECKS),
            },
            "required": ["alert_id", "check_ids"],
        },
    ),
    Tool(
        name="snooze_alert_check",
        description=(
            "Hold back an alert's notifications for one check, for `minutes` (15 by "
            "default); a running snooze is extended, to at most a day."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_ALERT_AND_CHECK,
                "minutes": {
                    "type": "integer",
                    "description": "1-1440. Defaults to 15.",
                },
            },
            "required": ["alert_id", "check_id"],
        },
    ),
    Tool(
        name="unsnooze_alert_check",
        description="End a snooze: the alert notifies for the check again.",
        inputSchema={
            "type": "object",
            "properties": _ALERT_AND_CHECK,
            "required": ["alert_id", "check_id"],
        },
    ),
]


async def handle_list_alerts(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminAlertCoreService.list_alerts(
            get_db(),
            page=page,
            per_page=per_page,
            is_enabled=_optional_bool(arguments.get("is_enabled"), "is_enabled"),
            is_global=_optional_bool(arguments.get("is_global"), "is_global"),
        )
    )


async def handle_get_alert(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminAlertCoreService.get_alert(
            get_db(), validate_uuid(arguments.get("alert_id"), "alert_id")
        )
    )


def _alert_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("alert_id"), "alert_id")


def _beside_the_id(arguments: dict[str, Any]) -> dict[str, Any]:
    """The route's body: every argument but the id its path holds."""
    return {key: value for key, value in arguments.items() if key != "alert_id"}


async def handle_create_alert(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminAlertCreate, arguments)
    return json_response(
        await AdminAlertCoreService.create_alert(
            get_db(), data, actor_is_admin=principal().actor_is_admin
        )
    )


async def handle_update_alert(arguments: dict[str, Any]) -> list[TextContent]:
    alert_id = _alert_id(arguments)
    data = changes_arg(AdminAlertUpdate, arguments)
    return json_response(
        await AdminAlertCoreService.update_alert(get_db(), alert_id, data)
    )


async def _set_enabled(
    arguments: dict[str, Any], *, enabled: bool
) -> list[TextContent]:
    return json_response(
        await AdminAlertCoreService.set_enabled(
            get_db(), _alert_id(arguments), enabled=enabled
        )
    )


async def handle_enable_alert(arguments: dict[str, Any]) -> list[TextContent]:
    return await _set_enabled(arguments, enabled=True)


async def handle_disable_alert(arguments: dict[str, Any]) -> list[TextContent]:
    return await _set_enabled(arguments, enabled=False)


async def handle_delete_alert(arguments: dict[str, Any]) -> list[TextContent]:
    await AdminAlertCoreService.delete_alert(get_db(), _alert_id(arguments))
    return text_response("Alert deleted")


async def handle_set_alert_providers(arguments: dict[str, Any]) -> list[TextContent]:
    alert_id = _alert_id(arguments)
    data = parse_body(AdminAlertProviders, _beside_the_id(arguments))
    return json_response(
        await AdminAlertCoreService.set_providers(get_db(), alert_id, data)
    )


async def handle_set_alert_checks(arguments: dict[str, Any]) -> list[TextContent]:
    alert_id = _alert_id(arguments)
    data = parse_body(AdminAlertChecks, _beside_the_id(arguments))
    return json_response(
        await AdminAlertCoreService.set_checks(
            get_db(), alert_id, data, actor_is_admin=principal().actor_is_admin
        )
    )


async def handle_snooze_alert_check(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminAlertCoreService.snooze(
            get_db(),
            principal().user.username,
            validate_uuid(arguments.get("alert_id"), "alert_id"),
            validate_uuid(arguments.get("check_id"), "check_id"),
            validate_int_range(
                arguments.get("minutes"), "minutes", default=15, minimum=1, maximum=1440
            ),
        )
    )


async def handle_unsnooze_alert_check(arguments: dict[str, Any]) -> list[TextContent]:
    await AdminAlertCoreService.unsnooze(
        get_db(),
        principal().user.username,
        validate_uuid(arguments.get("alert_id"), "alert_id"),
        validate_uuid(arguments.get("check_id"), "check_id"),
    )
    return text_response("Snooze ended")


HANDLERS = {
    "list_alerts": handle_list_alerts,
    "get_alert": handle_get_alert,
    "create_alert": handle_create_alert,
    "update_alert": handle_update_alert,
    "enable_alert": handle_enable_alert,
    "disable_alert": handle_disable_alert,
    "delete_alert": handle_delete_alert,
    "set_alert_providers": handle_set_alert_providers,
    "set_alert_checks": handle_set_alert_checks,
    "snooze_alert_check": handle_snooze_alert_check,
    "unsnooze_alert_check": handle_unsnooze_alert_check,
}
