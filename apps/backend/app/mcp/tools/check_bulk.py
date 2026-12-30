"""Check tools beyond one check's settings: delete, dependents, bulk, export, import.

Each wraps the call the matching /api/v1/admin route makes, with the caller's
authority over a synthetic check (`actor_is_admin`: the user's role and the token's
`checks:admin`), so a tool never does what its route would refuse.
"""

from typing import Any

from mcp.types import TextContent, Tool

from app.core.check_config import TYPE_FIELDS
from app.core.synthetic_guard import SYNTHETIC
from app.mcp.authorization import require_tool_scope
from app.mcp.context import get_db
from app.mcp.formatting import json_response, selected_response, text_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    body_schema,
    bool_arg,
    fields_arg,
    fields_property,
    principal,
    without,
)
from app.mcp.validators import MCPValidationError, parse_body, validate_uuid
from app.schemas.admin_check_schema import (
    AdminBulkChecks,
    AdminBulkCreate,
    AdminBulkModify,
    AdminCheckDependents,
    AdminCheckImport,
)
from app.schemas.check_schema import CheckResponse
from app.schemas.import_export_schema import CheckExportDocument
from app.services.core.admin_check_core_service import AdminCheckCoreService
from app.services.core.check_dry_run_core_service import CheckDryRunCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService

_CHECK_ID = {"check_id": {"type": "string", "description": "Check UUID"}}
_AGENT_ID = {"agent_id": {"type": "string", "description": "Agent UUID"}}

_READ_THE_JOB = (
    "Runs in the background: returns the maintenance job at once, and "
    "get_maintenance_job with its id says how it ended (counts and first errors)."
)
_WHOLE_SELECTION = (
    "Name the checks by `filters`, list_checks' own (agent_id, check_type, tag, search, "
    "enabled_only, status), with expected_count, the total count_checks gives for them: "
    '{"filters": {"tag": "lab"}, "expected_count": 93}. Any other number matching '
    "refuses the call, so no ids need listing. check_ids, 1 to 10,000, is for checks no "
    "filter picks out. An unknown id refuses the whole call too, and so does a "
    "synthetic check unless the caller is an admin whose token grants checks:admin."
)
_DRY_RUN = (
    "With dry_run it answers at once with what it would do to each check and why any "
    "is refused, and changes and queues nothing."
)
# The checks a dry run lists to an assistant, the refused ones first; its counts are whole.
_LISTED = 200
# /mcp reads at most 1 MiB of a request (`MCP_MAX_BODY`).
_BODY_LIMIT = "A larger call is refused whole (HTTP 413), so split it."


def _with_id(id_property: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """`body`, an object schema, with the id its route takes in the path beside it."""
    return {
        **body,
        "properties": {**id_property, **body["properties"]},
        "required": [*id_property, *body.get("required", [])],
    }


_DEPENDENTS = body_schema(AdminCheckDependents)

TOOLS: list[Tool] = [
    Tool(
        name="delete_check",
        description=(
            "Delete a check and all its results, for good. The checks that depend on "
            "it (list_check_dependents) move up to its own parent. To stop a check "
            "and keep its history, use disable_check."
        ),
        inputSchema={
            "type": "object",
            "properties": _CHECK_ID,
            "required": ["check_id"],
        },
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="list_check_dependents",
        description=(
            "The checks that depend on a check itself: while it is down, their "
            "notifications are held back, and so are those of the checks that depend "
            "on them. Heartbeats are left out: list_heartbeats says what each depends on."
        ),
        inputSchema={
            "type": "object",
            "properties": {**_CHECK_ID, **fields_property(CheckResponse)},
            "required": ["check_id"],
        },
    ),
    Tool(
        name="set_check_dependents",
        description=(
            "Make exactly these checks depend on a check. dependent_ids is the whole "
            "set: a dependent it leaves out is detached, and an empty list detaches "
            "them all. One that depended on another check moves here. A chain holds at "
            "most 8 checks and never loops. Heartbeats that depend on it stay: what one "
            "depends on is set with update_heartbeat. Returns how many were added and "
            "removed."
        ),
        inputSchema=_with_id(_CHECK_ID, {**_DEPENDENTS, "required": ["dependent_ids"]}),
    ),
    Tool(
        name="bulk_create_checks",
        description=(
            "Create one check per URL on an agent, all with one call, each given the "
            "alerts in alert_ids (which needs alerts:write too). An http:// or "
            "https:// URL, or one with no scheme, makes an http check; tcp://host:port "
            "and other schemes make the check type they name. To make checks of mixed "
            "types with every setting, use import_checks. Takes up to 10,000 URLs in "
            f"at most 1 MiB, about 100 bytes a URL. {_BODY_LIMIT} {_READ_THE_JOB} {_DRY_RUN}"
        ),
        inputSchema=body_schema(AdminBulkCreate),
    ),
    Tool(
        name="bulk_enable_checks",
        description=(
            f"Turn many checks on, now. {_WHOLE_SELECTION} Returns how many succeeded "
            f"and failed. {_DRY_RUN}"
        ),
        inputSchema=body_schema(AdminBulkChecks),
    ),
    Tool(
        name="bulk_disable_checks",
        description=(
            f"Turn many checks off, now. {_WHOLE_SELECTION} Returns how many succeeded "
            f"and failed. {_DRY_RUN}"
        ),
        inputSchema=body_schema(AdminBulkChecks),
    ),
    Tool(
        name="bulk_update_checks",
        description=(
            "Make the same change to many checks: interval_seconds, timeout_seconds, "
            "retry_attempts, agent_id (moves them to that agent), alert_id (assigns "
            "that alert to them), add_tags and remove_tags (each check keeps its other "
            f"tags) or tags (replaces every tag). {_WHOLE_SELECTION} {_READ_THE_JOB} "
            f"{_DRY_RUN}"
        ),
        inputSchema=body_schema(AdminBulkModify),
    ),
    Tool(
        name="bulk_delete_checks",
        description=(
            f"Delete many checks and all their results, for good. {_WHOLE_SELECTION} "
            "Checks that depend on them move up to the nearest check above that stays. "
            "`filters` takes no status here: name checks chosen by their health by "
            f"check_ids. {_READ_THE_JOB} {_DRY_RUN}"
        ),
        inputSchema=body_schema(AdminBulkChecks),
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="export_checks",
        description=(
            "Every check of an agent with all its settings, in the form import_checks "
            "takes: pass its `checks` list on, to copy an agent's checks to another "
            "agent or another LuxSwirl server. It carries the checks' credentials "
            "(connection strings, URLs with passwords), so it is an admin's. Header "
            "values and bodies are left out, and named in `left_out`, unless "
            "with_credentials. The "
            "result is whole, not paged, and about 580 bytes a check: about 65 KB for "
            "110 checks. A setting the check does not have is null where the "
            "check could have it, so that replacing from the export clears it, and "
            "left out where its type has none; include_nulls returns every one, as "
            "the admin API does."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_AGENT_ID,
                "include_nulls": {
                    "type": "boolean",
                    "description": "Return null settings too. Defaults to false.",
                },
                "with_credentials": {
                    "type": "boolean",
                    "description": "Header values and bodies too. Defaults to false.",
                },
            },
            "required": ["agent_id"],
        },
    ),
    Tool(
        name="import_checks",
        description=(
            "Create many checks of any type on an agent with one call, from "
            "export_checks' `checks` or a list you write (only name, check_type and "
            "target are required). mode `merge` skips a check whose name the agent "
            "has; `replace` changes what the entry names and clears what it names as "
            "null. depends_on names another check of the same "
            "agent or list, in any order. The job's failure_count counts entries not "
            "made; parent_not_linked names checks made without the parent they name. "
            "One bad entry refuses the call and names it. Takes up to "
            "10,000 checks in at most 1 MiB: about 1,800 as exported. "
            f"{_BODY_LIMIT} {_READ_THE_JOB} {_DRY_RUN}"
        ),
        inputSchema=_with_id(_AGENT_ID, body_schema(AdminCheckImport)),
        annotations=DESTRUCTIVE,
    ),
]


async def handle_delete_check(arguments: dict[str, Any]) -> list[TextContent]:
    await AdminCheckCoreService.delete_check(
        get_db(),
        validate_uuid(arguments.get("check_id"), "check_id"),
        actor_is_admin=principal().actor_is_admin,
    )
    return text_response("Check deleted")


async def handle_list_check_dependents(arguments: dict[str, Any]) -> list[TextContent]:
    fields = fields_arg(arguments, CheckResponse)
    return selected_response(
        await AdminCheckCoreService.list_dependents(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
        ),
        fields,
    )


async def handle_set_check_dependents(arguments: dict[str, Any]) -> list[TextContent]:
    check_id = validate_uuid(arguments.get("check_id"), "check_id")
    # The route's body defaults to the empty set, which detaches every dependent: a
    # call that forgot the list is told so instead.
    if "dependent_ids" not in arguments:
        raise MCPValidationError("dependent_ids is required ([] detaches them all)")
    data = parse_body(AdminCheckDependents, without(arguments, "check_id"))
    return json_response(
        await AdminCheckCoreService.set_dependents(
            get_db(), check_id, data, actor_is_admin=principal().actor_is_admin
        )
    )


async def handle_bulk_create_checks(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminBulkCreate, arguments)
    # As on the route (`ScopedBulkCreate`): assigning alerts reaches their family.
    if data.alert_ids:
        require_tool_scope(principal(), "bulk_create_checks", "alerts:write")
    if data.dry_run:
        return json_response(
            await CheckDryRunCoreService.create(get_db(), data, listed=_LISTED)
        )
    return json_response(
        await CheckTransferCoreService.enqueue_bulk_create(
            get_db(), principal().user.id, data.agent_id, data.items, data.alert_ids
        )
    )


async def _bulk_set_enabled(
    arguments: dict[str, Any], *, enabled: bool
) -> list[TextContent]:
    data = parse_body(AdminBulkChecks, arguments)
    actor_is_admin = principal().actor_is_admin
    if data.dry_run:
        return json_response(
            await CheckDryRunCoreService.set_enabled(
                get_db(),
                data,
                enabled=enabled,
                actor_is_admin=actor_is_admin,
                listed=_LISTED,
            )
        )
    done = await AdminCheckCoreService.bulk_set_enabled(
        get_db(), data, enabled=enabled, actor_is_admin=actor_is_admin
    )
    return json_response(done.model_dump(exclude_unset=True))


async def handle_bulk_enable_checks(arguments: dict[str, Any]) -> list[TextContent]:
    return await _bulk_set_enabled(arguments, enabled=True)


async def handle_bulk_disable_checks(arguments: dict[str, Any]) -> list[TextContent]:
    return await _bulk_set_enabled(arguments, enabled=False)


async def handle_bulk_update_checks(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminBulkModify, arguments)
    # As on the route (`ScopedBulkModify`).
    if data.alert_id:
        require_tool_scope(principal(), "bulk_update_checks", "alerts:write")
    if data.dry_run:
        return json_response(
            await CheckDryRunCoreService.modify(
                get_db(),
                data,
                actor_is_admin=principal().actor_is_admin,
                listed=_LISTED,
            )
        )
    return json_response(
        await AdminCheckCoreService.enqueue_bulk_modify(
            get_db(),
            principal().user.id,
            data,
            actor_is_admin=principal().actor_is_admin,
        )
    )


async def handle_bulk_delete_checks(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminBulkChecks, arguments)
    if data.dry_run:
        return json_response(
            await CheckDryRunCoreService.delete(
                get_db(),
                data,
                actor_is_admin=principal().actor_is_admin,
                listed=_LISTED,
            )
        )
    return json_response(
        await AdminCheckCoreService.enqueue_bulk_delete(
            get_db(),
            principal().user.id,
            data,
            actor_is_admin=principal().actor_is_admin,
        )
    )


def _without_nulls(document: CheckExportDocument) -> dict[str, Any]:
    """`document` without the nulls an import reads as it reads their absence: the
    settings a check's type does not have, and half of a pair (its parent, its
    placement). Any other null stays: an import that replaces a check leaves a setting
    alone when the entry says nothing, and clears it on a null."""
    whole = document.model_dump(mode="json", exclude={"checks"})
    checks = []
    for check in document.checks:
        clearable = {
            "tags",
            "description",
            "resend_notification_after",
            "latency_warn_ms",
            "latency_fail_ms",
            *TYPE_FIELDS.get(check.check_type, ()),
        }
        if check.depends_on_check_id is None:
            clearable.add("depends_on")
        if check.check_type == SYNTHETIC:
            clearable.add("script_code")
        entry = check.model_dump(mode="json")
        checks.append(
            {k: v for k, v in entry.items() if v is not None or k in clearable}
        )
    return {**whole, "checks": checks}


async def handle_export_checks(arguments: dict[str, Any]) -> list[TextContent]:
    agent_id = validate_uuid(arguments.get("agent_id"), "agent_id")
    whole = bool_arg(arguments.get("include_nulls"), "include_nulls", default=False)
    document = await CheckTransferCoreService.export_document(
        get_db(),
        agent_id,
        with_credentials=bool_arg(
            arguments.get("with_credentials"), "with_credentials", default=False
        ),
    )
    return json_response(document if whole else _without_nulls(document))


async def handle_import_checks(arguments: dict[str, Any]) -> list[TextContent]:
    agent_id = validate_uuid(arguments.get("agent_id"), "agent_id")
    data = parse_body(AdminCheckImport, without(arguments, "agent_id"))
    if data.dry_run:
        return json_response(
            await CheckDryRunCoreService.import_checks(
                get_db(), agent_id, data, listed=_LISTED
            )
        )
    return json_response(
        await CheckTransferCoreService.enqueue_import_checks(
            get_db(), principal().user.id, agent_id, data.mode, data.checks
        )
    )


HANDLERS = {
    "delete_check": handle_delete_check,
    "list_check_dependents": handle_list_check_dependents,
    "set_check_dependents": handle_set_check_dependents,
    "bulk_create_checks": handle_bulk_create_checks,
    "bulk_enable_checks": handle_bulk_enable_checks,
    "bulk_disable_checks": handle_bulk_disable_checks,
    "bulk_update_checks": handle_bulk_update_checks,
    "bulk_delete_checks": handle_bulk_delete_checks,
    "export_checks": handle_export_checks,
    "import_checks": handle_import_checks,
}
