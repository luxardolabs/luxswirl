"""Check tools: list, count, read, results, history and summary; create, edit, clone, enable, disable.

Each wraps the call the matching /api/v1/admin/checks route makes, with the caller's
role, so a viewer reads every credential masked and a synthetic check stays an
admin's, by the core services' own rules.
"""

import asyncio
import base64
from datetime import datetime
from typing import Any

from mcp.types import ImageContent, TextContent, Tool

from app.core.history_window import MAX_POINTS, MIN_POINTS
from app.core.png_image import unfit_for_an_assistant
from app.core.query_params import empty_to_none
from app.mcp.context import get_base_url, get_db
from app.mcp.formatting import json_response, selected_response
from app.mcp.tools._base import (
    PAGE_PROPERTIES,
    WHICH_ERROR_TO_READ,
    body_schema,
    bool_arg,
    choice,
    fields_arg,
    fields_property,
    optional_bool_arg,
    page_args,
    principal,
    text_arg,
    without,
)
from app.mcp.tools._changes import changes_arg
from app.mcp.validators import (
    MCPValidationError,
    parse_body,
    validate_int_range,
    validate_optional_uuid,
    validate_uuid,
)
from app.models.enum_model import ArtifactContentType, CheckHealthStatus, CheckType
from app.schemas.admin_check_schema import (
    AdminCheckClone,
    AdminCheckCreate,
    AdminCheckUpdate,
)
from app.schemas.check_schema import CheckResponse
from app.schemas.check_type_schema import AGENT_CHECK_TYPES
from app.services.core.admin_check_core_service import AdminCheckCoreService
from app.services.core.admin_check_result_core_service import (
    MAX_HOURS,
    AdminCheckResultCoreService,
)

_CHECK_ID = {"check_id": {"type": "string", "description": "Check UUID"}}
_WINDOW = {
    "hours": {
        "type": "integer",
        "description": f"How many hours back, 1-{MAX_HOURS}. Defaults to 24.",
    },
    "since": {
        "type": "string",
        "description": (
            "ISO 8601 start, in place of hours, at most "
            f"{MAX_HOURS // 24} days ago: since a deploy, say"
        ),
    },
}


def _when(value: Any, field_name: str) -> datetime | None:
    value = empty_to_none(value)
    if value is None:
        return None
    if not isinstance(value, str):
        raise MCPValidationError(f"{field_name} must be an ISO 8601 datetime")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise MCPValidationError(
            f"Invalid {field_name}: {value!r}. Use ISO 8601, e.g. 2026-10-27T12:00:00Z"
        ) from None


_FIELDS = fields_property(CheckResponse)
_CREATE_BODY = body_schema(AdminCheckCreate)
_FILTERS: dict[str, Any] = {
    "agent_id": {
        "type": "string",
        "description": "Only this agent's checks",
    },
    "check_type": {
        "type": "string",
        "enum": [t.value for t in AGENT_CHECK_TYPES],
        "description": "Only checks of this type",
    },
    "enabled_only": {
        "type": "boolean",
        "description": "Only enabled checks",
    },
    "tag": {
        "type": "string",
        "maxLength": 100,
        "description": "Only checks with this tag",
    },
    "search": {
        "type": "string",
        "maxLength": 255,
        "description": "Match the check's name or target",
    },
    "status": {
        "type": "string",
        "enum": [s.value for s in CheckHealthStatus],
        "description": "Only checks of this health",
    },
}

TOOLS: list[Tool] = [
    Tool(
        name="list_checks",
        description=(
            "One page of monitoring checks, filtered by agent, type, tag, enabled, "
            "health or a name/target search. Returns each check's id, type, target, "
            "settings and health: latest_status (up, down, or unknown when it has no "
            "current result), latest_latency_ms and success_rate_24h. A whole check is "
            "long: pass `fields`. To count checks, use count_checks."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                **_FILTERS,
                **_FIELDS,
            },
        },
    ),
    Tool(
        name="count_checks",
        description=(
            "How many checks match list_checks' filters (all of them with none), and "
            "the tags those checks carry with how many carry each, most used first."
        ),
        inputSchema={"type": "object", "properties": _FILTERS},
    ),
    Tool(
        name="get_check",
        description="One check: its type, target, schedule, alerts and settings.",
        inputSchema={
            "type": "object",
            "properties": {**_CHECK_ID, **_FIELDS},
            "required": ["check_id"],
        },
    ),
    Tool(
        name="get_check_results",
        description=(
            "One page of a check's raw results, newest first, in a since/until window "
            "(the last 24 hours by default, at most 31 days). success false lists "
            f"the failed ones alone. {WHICH_ERROR_TO_READ}"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_CHECK_ID,
                **PAGE_PROPERTIES,
                "since": {"type": "string", "description": "ISO 8601 start"},
                "until": {
                    "type": "string",
                    "description": "ISO 8601 end; now if absent",
                },
                "success": {
                    "type": "boolean",
                    "description": "false: failed results alone; true: passed ones",
                },
            },
            "required": ["check_id"],
        },
    ),
    Tool(
        name="get_check_result",
        description=(
            "One result of a check, whole: what get_check_results lists, with its "
            "artifacts' names and sizes (get_check_artifact opens one). "
            "response_data, for an editor, is the first 4 KB "
            "of a failed answer, for a check whose keep_failed_answer was on, or "
            "the end of what a heartbeat's job sent as it failed; it is null otherwise "
            "and for a viewer, and error, error_kind, http_status_code and metrics say "
            f"what the service answered. {WHICH_ERROR_TO_READ}"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_CHECK_ID,
                "result_id": {
                    "type": "string",
                    "description": "The result's id, from get_check_results",
                },
            },
            "required": ["check_id", "result_id"],
        },
    ),
    Tool(
        name="get_check_artifact",
        description=(
            "Look at what a synthetic check's browser recorded in one run: a "
            "screenshot comes back as an image; a trace, or an image too large to "
            "take, as the address a signed-in editor opens it at. Use this to see why "
            "a run failed: get_check_results finds the run, get_check_result its "
            "artifacts. Every failed run keeps its own for the retention, and of the "
            "runs that passed only the check's newest does, to compare with."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_CHECK_ID,
                "result_id": {
                    "type": "string",
                    "description": "The run's result id, from get_check_results",
                },
                "artifact_id": {
                    "type": "string",
                    "description": "The artifact's id, from get_check_result",
                },
            },
            "required": ["check_id", "result_id", "artifact_id"],
        },
    ),
    Tool(
        name="get_check_history",
        description=(
            "A check's results over the last hours, or since a time, in time buckets: "
            "whether every result in each passed, its mean latency and its error. Use "
            "this for trends ('was it flapping overnight?'). Up to 500 points; pass "
            "max_points for a short reply."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_CHECK_ID,
                **_WINDOW,
                "max_points": {
                    "type": "integer",
                    "description": (
                        f"At most this many points, {MIN_POINTS}-{MAX_POINTS}: the "
                        "buckets widen to fit. bucket_seconds says how wide."
                    ),
                },
            },
            "required": ["check_id"],
        },
    ),
    Tool(
        name="get_check_summary",
        description=(
            "A check's results over the last hours, or since a time, counted (up, down, "
            "uptime, latency), and its latest result. Use this to answer 'is it up, and "
            "how has it been?'."
        ),
        inputSchema={
            "type": "object",
            "properties": {**_CHECK_ID, **_WINDOW},
            "required": ["check_id"],
        },
    ),
    Tool(
        name="create_check",
        description=(
            "Create a check on an agent: the same body as POST /api/v1/admin/checks. "
            "A synthetic check is an admin's. Returns the check; pass `fields` for a "
            "short reply. For many checks, use bulk_create_checks or import_checks."
        ),
        inputSchema={
            **_CREATE_BODY,
            "properties": {**_CREATE_BODY["properties"], **_FIELDS},
        },
    ),
    Tool(
        name="update_check",
        description=(
            "Change a check: `changes` is the same body as PATCH "
            "/api/v1/admin/checks/{id}, and a field left out is unchanged. `tags` "
            "replaces every tag; add_tags and remove_tags change only those named. "
            "Returns the check; pass `fields` for a short reply. For the same change "
            "to many checks, use bulk_update_checks."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_CHECK_ID,
                "changes": body_schema(AdminCheckUpdate),
                **_FIELDS,
            },
            "required": ["check_id", "changes"],
        },
    ),
    Tool(
        name="clone_check",
        description=(
            "Copy a check, optionally to another agent and with changes: `changes` is "
            "the same body as POST /api/v1/admin/checks/{id}/clone. The copy is assigned "
            "the check's alerts, which needs alerts:write too."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_CHECK_ID,
                "changes": body_schema(AdminCheckClone),
                **_FIELDS,
            },
            "required": ["check_id"],
        },
    ),
    Tool(
        name="enable_check",
        description="Turn a check on: its agent runs it from its next config fetch.",
        inputSchema={
            "type": "object",
            "properties": {**_CHECK_ID, **_FIELDS},
            "required": ["check_id"],
        },
    ),
    Tool(
        name="disable_check",
        description="Turn a check off: its agent stops running it.",
        inputSchema={
            "type": "object",
            "properties": {**_CHECK_ID, **_FIELDS},
            "required": ["check_id"],
        },
    ),
]


def _filters(arguments: dict[str, Any]) -> dict[str, Any]:
    """The filters list_checks and count_checks take, as their core calls name them."""
    check_type = choice(arguments.get("check_type"), CheckType, "check_type")
    if check_type == CheckType.HEARTBEAT:
        raise MCPValidationError("list_heartbeats lists the heartbeats")
    return {
        "agent_id": validate_optional_uuid(arguments.get("agent_id"), "agent_id"),
        "check_type": check_type.value if check_type else None,
        "enabled_only": bool_arg(
            arguments.get("enabled_only"), "enabled_only", default=False
        ),
        "tag": text_arg(arguments.get("tag"), "tag", max_length=100),
        "search": text_arg(arguments.get("search"), "search", max_length=255),
        "status": choice(arguments.get("status"), CheckHealthStatus, "status"),
    }


async def handle_list_checks(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    fields = fields_arg(arguments, CheckResponse)
    return selected_response(
        await AdminCheckCoreService.list_checks(
            get_db(),
            principal().user.role,
            page=page,
            per_page=per_page,
            **_filters(arguments),
        ),
        fields,
    )


async def handle_count_checks(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminCheckCoreService.count_checks(
            get_db(), principal().user.role, **_filters(arguments)
        )
    )


async def handle_get_check(arguments: dict[str, Any]) -> list[TextContent]:
    fields = fields_arg(arguments, CheckResponse)
    return selected_response(
        await AdminCheckCoreService.get_check(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
        ),
        fields,
    )


async def handle_get_check_results(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminCheckResultCoreService.list_results(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
            since=_when(arguments.get("since"), "since"),
            until=_when(arguments.get("until"), "until"),
            success=optional_bool_arg(arguments.get("success"), "success"),
            page=page,
            per_page=per_page,
        )
    )


async def handle_get_check_result(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminCheckResultCoreService.get_result(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
            validate_uuid(arguments.get("result_id"), "result_id"),
        )
    )


def _hours(arguments: dict[str, Any]) -> int:
    return validate_int_range(
        arguments.get("hours"), "hours", default=24, minimum=1, maximum=MAX_HOURS
    )


async def handle_get_check_artifact(
    arguments: dict[str, Any],
) -> list[TextContent | ImageContent]:
    artifact = await AdminCheckResultCoreService.get_artifact(
        get_db(),
        validate_uuid(arguments.get("check_id"), "check_id"),
        validate_uuid(arguments.get("result_id"), "result_id"),
        validate_uuid(arguments.get("artifact_id"), "artifact_id"),
    )
    is_image = artifact.content_type == ArtifactContentType.PNG
    refused = (
        await asyncio.to_thread(unfit_for_an_assistant, artifact.data)
        if is_image
        else None
    )
    about: dict[str, Any] = {
        **artifact.model_dump(mode="json", exclude={"data"}),
        "content_path": AdminCheckResultCoreService.content_path(
            artifact.check_id, artifact.check_result_id, artifact.id
        ),
        "url": f"{get_base_url()}/artifacts/{artifact.id}/view",
    }
    if refused is not None:
        about["not_shown"] = refused
    answer: list[TextContent | ImageContent] = [*json_response(about)]
    if is_image and refused is None:
        answer.append(
            ImageContent(
                type="image",
                data=base64.b64encode(artifact.data).decode("ascii"),
                mimeType=artifact.content_type.value,
            )
        )
    return answer


async def handle_get_check_history(arguments: dict[str, Any]) -> list[TextContent]:
    max_points = arguments.get("max_points")
    return json_response(
        await AdminCheckResultCoreService.history(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
            _hours(arguments),
            since=_when(arguments.get("since"), "since"),
            max_points=None
            if max_points is None
            else validate_int_range(
                max_points,
                "max_points",
                default=MAX_POINTS,
                minimum=MIN_POINTS,
                maximum=MAX_POINTS,
            ),
        )
    )


async def handle_get_check_summary(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminCheckResultCoreService.summary(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
            _hours(arguments),
            since=_when(arguments.get("since"), "since"),
        )
    )


async def handle_create_check(arguments: dict[str, Any]) -> list[TextContent]:
    fields = fields_arg(arguments, CheckResponse)
    data = parse_body(AdminCheckCreate, without(arguments, "fields"))
    return selected_response(
        await AdminCheckCoreService.create_check(
            get_db(),
            principal().user.role,
            data,
            actor_is_admin=principal().actor_is_admin,
        ),
        fields,
    )


async def handle_update_check(arguments: dict[str, Any]) -> list[TextContent]:
    fields = fields_arg(arguments, CheckResponse)
    check_id = validate_uuid(arguments.get("check_id"), "check_id")
    data = changes_arg(AdminCheckUpdate, arguments)
    return selected_response(
        await AdminCheckCoreService.update_check(
            get_db(),
            principal().user.role,
            check_id,
            data,
            actor_is_admin=principal().actor_is_admin,
        ),
        fields,
    )


async def handle_clone_check(arguments: dict[str, Any]) -> list[TextContent]:
    fields = fields_arg(arguments, CheckResponse)
    check_id = validate_uuid(arguments.get("check_id"), "check_id")
    data = parse_body(AdminCheckClone, arguments.get("changes") or {})
    return selected_response(
        await AdminCheckCoreService.clone_check(
            get_db(),
            principal().user.role,
            check_id,
            data,
            actor_is_admin=principal().actor_is_admin,
            may_assign_alerts=principal().may_assign_alerts,
        ),
        fields,
    )


async def _set_enabled(
    arguments: dict[str, Any], *, enabled: bool
) -> list[TextContent]:
    fields = fields_arg(arguments, CheckResponse)
    return selected_response(
        await AdminCheckCoreService.set_enabled(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
            enabled=enabled,
            actor_is_admin=principal().actor_is_admin,
        ),
        fields,
    )


async def handle_enable_check(arguments: dict[str, Any]) -> list[TextContent]:
    return await _set_enabled(arguments, enabled=True)


async def handle_disable_check(arguments: dict[str, Any]) -> list[TextContent]:
    return await _set_enabled(arguments, enabled=False)


HANDLERS = {
    "list_checks": handle_list_checks,
    "count_checks": handle_count_checks,
    "get_check": handle_get_check,
    "get_check_results": handle_get_check_results,
    "get_check_result": handle_get_check_result,
    "get_check_artifact": handle_get_check_artifact,
    "get_check_history": handle_get_check_history,
    "get_check_summary": handle_get_check_summary,
    "create_check": handle_create_check,
    "update_check": handle_update_check,
    "clone_check": handle_clone_check,
    "enable_check": handle_enable_check,
    "disable_check": handle_disable_check,
}
