"""Status page tools: the pages a person opens to see how the checks are doing.

Each wraps the call the matching /api/v1/admin/status-pages route makes. A page is
answered with its address, which the admin API leaves to its caller: an agent tells
a person where to look, and knows only this server's MCP endpoint.
"""

from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.mcp.context import get_base_url, get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    body_schema,
    bool_arg,
    page_args,
    principal,
)
from app.mcp.tools._changes import changes_arg
from app.mcp.validators import parse_body, validate_uuid
from app.schemas.admin_status_page_schema import (
    MAX_FILTER_GROUPS,
    MAX_GROUP_CHECKS,
    MAX_ITEMS,
    MAX_PAGE_CHECKS,
    AdminStatusPage,
    AdminStatusPageCreate,
    AdminStatusPageItems,
    AdminStatusPageUpdate,
)
from app.services.core.admin_status_page_core_service import (
    AdminStatusPageCoreService,
)

_PAGE_ID = {
    "status_page_id": {"type": "string", "description": "Status page UUID"},
}

_ITEMS = (
    "`items` is the page's layout, top to bottom. An item is one of:\n"
    '- a filter group, {"type": "group", "name": "Network", "filter": {"tags": '
    '["net"]}, "sort_by": "status", "sort_direction": "desc"}: it shows the checks '
    "that match when the page is opened, so a check tagged later appears by itself. "
    "`filter` takes tags, exclude_tags, check_type, agent_id and search, and a check must match "
    "each one given; for tags it (or its agent) needs any one of those listed, not "
    "all, so more tags show more checks; exclude_tags leaves out a check that has (or "
    "whose agent has) any one of them. `name` is the title people read; it need "
    "not be the tag.\n"
    '- a listed group, {"type": "group", "name": "Core", "checks": ["<check id>", '
    "...]}: exactly those checks.\n"
    '- one check on its own, {"type": "check", "check_id": "<check id>"}, each check '
    "at most once this way.\n"
    "A group takes `filter` or `checks`, never both, and optionally `collapsed` "
    "(drawn closed until a visitor opens it), "
    "`sort_by` (manual, name, status, latency, uptime) and `sort_direction` (asc, "
    "desc): status desc puts the failing checks first. There is no text or heading "
    "item: a group's name is its heading, and the page's `description` is its text. "
    "The page's own `filter` (agent_id, tags) holds for every filter group besides the "
    "group's own, so a page for one site names its agent once; listed groups and "
    "checks are not filtered. "
    f"At most {MAX_ITEMS} items, {MAX_FILTER_GROUPS} filter groups, "
    f"{MAX_GROUP_CHECKS} checks a group and {MAX_PAGE_CHECKS} named checks a page."
)
_URL = "The answer's `url` is the address a person opens."
_PRIVATE = (
    "A page is private (a person must sign in to see it) unless is_public is true: a "
    "public page shows its checks' names, types, health, latency and uptime, never "
    "their targets, to anyone who has the address, so set it only when that was "
    "asked for."
)


def _with_page_id(schema: dict[str, Any]) -> dict[str, Any]:
    """A body's schema that also takes the page's id."""
    return {
        **schema,
        "properties": {**_PAGE_ID, **schema["properties"]},
        "required": ["status_page_id", *schema.get("required", [])],
    }


TOOLS: list[Tool] = [
    Tool(
        name="list_status_pages",
        description=(
            "One page of status pages (what a person may call a dashboard) by name, "
            "each with its items and the `url` a person opens."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "is_public": {
                    "type": "boolean",
                    "description": "Only public pages (true) or private ones (false)",
                },
            },
        },
    ),
    Tool(
        name="get_status_page",
        description=(
            "One status page: its settings, its items in order and the `url` a person "
            "opens. The health of its checks is on the page itself; to read it here, "
            "use list_checks with a group's filter and the page's, and status=down."
        ),
        inputSchema={
            "type": "object",
            "properties": _PAGE_ID,
            "required": ["status_page_id"],
        },
    ),
    Tool(
        name="create_status_page",
        description=(
            "Create a status page: a dashboard of checks in titled groups, each "
            "showing how many of its checks are failing and which. The same body as "
            f"POST /api/v1/admin/status-pages. {_PRIVATE} `slug` is the last part of "
            "its address (letters, digits, hyphens, underscores; not already taken). "
            f"{_URL}\n{_ITEMS}"
        ),
        inputSchema=body_schema(AdminStatusPageCreate),
    ),
    Tool(
        name="update_status_page",
        description=(
            "Change a status page's name, slug, description, visibility, page-wide "
            "filter (null clears it, and every check is then shown again) or "
            "status-bar window: `changes` is the same body as PATCH "
            "/api/v1/admin/status-pages/{id}, and a field left out is unchanged. Its "
            "items are changed with set_status_page_items. A new slug ends the old "
            f"address. {_PRIVATE} {_URL}"
        ),
        inputSchema={
            "type": "object",
            "properties": {**_PAGE_ID, "changes": body_schema(AdminStatusPageUpdate)},
            "required": ["status_page_id", "changes"],
        },
    ),
    Tool(
        name="set_status_page_items",
        description=(
            "Make exactly these items the page's, in this order. What the list "
            "leaves out is taken off the page, so to add or move one, read the page "
            "with get_status_page and send every item to keep, without the `order` "
            "it reads back. No check is ever deleted by this.\n"
            f"{_ITEMS}"
        ),
        inputSchema=_with_page_id(body_schema(AdminStatusPageItems)),
    ),
    Tool(
        name="delete_status_page",
        description=(
            "Delete a status page in the background; its checks are kept. Returns "
            "the queued job: read its outcome with get_maintenance_job."
        ),
        inputSchema={
            "type": "object",
            "properties": _PAGE_ID,
            "required": ["status_page_id"],
        },
        annotations=DESTRUCTIVE,
    ),
]


def _with_url(page: AdminStatusPage) -> dict[str, Any]:
    return {
        **page.model_dump(mode="json"),
        "url": f"{get_base_url()}/status/{page.slug}",
    }


def _page_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("status_page_id"), "status_page_id")


async def handle_list_status_pages(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    is_public = arguments.get("is_public")
    pages = await AdminStatusPageCoreService.list_pages(
        get_db(),
        page=page,
        per_page=per_page,
        is_public=(
            None
            if is_public is None
            else bool_arg(is_public, "is_public", default=False)
        ),
    )
    return json_response(
        {
            **pages.model_dump(mode="json"),
            "items": [_with_url(item) for item in pages.items],
        }
    )


async def handle_get_status_page(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        _with_url(
            await AdminStatusPageCoreService.get_page(get_db(), _page_id(arguments))
        )
    )


async def handle_create_status_page(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminStatusPageCreate, arguments)
    return json_response(
        _with_url(await AdminStatusPageCoreService.create_page(get_db(), data))
    )


async def handle_update_status_page(arguments: dict[str, Any]) -> list[TextContent]:
    page_id = _page_id(arguments)
    data = changes_arg(AdminStatusPageUpdate, arguments)
    return json_response(
        _with_url(await AdminStatusPageCoreService.update_page(get_db(), page_id, data))
    )


async def handle_set_status_page_items(
    arguments: dict[str, Any],
) -> list[TextContent]:
    page_id = _page_id(arguments)
    data = parse_body(
        AdminStatusPageItems,
        {k: v for k, v in arguments.items() if k != "status_page_id"},
    )
    return json_response(
        _with_url(
            await AdminStatusPageCoreService.replace_items(get_db(), page_id, data)
        )
    )


async def handle_delete_status_page(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminStatusPageCoreService.delete_page(
            get_db(), _page_id(arguments), principal().user.id
        )
    )


HANDLERS = {
    "list_status_pages": handle_list_status_pages,
    "get_status_page": handle_get_status_page,
    "create_status_page": handle_create_status_page,
    "update_status_page": handle_update_status_page,
    "set_status_page_items": handle_set_status_page_items,
    "delete_status_page": handle_delete_status_page,
}
