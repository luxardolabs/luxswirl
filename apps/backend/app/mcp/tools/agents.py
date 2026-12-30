"""Agent tools: the agents that run the checks, their lifecycle and their keys.

Each wraps the call the matching /api/v1/admin/agents route makes. A change that
puts a synthetic check on an agent, or deletes an agent that owns one, is an
admin's, by the core service's own rule.
"""

from typing import Any

from mcp.types import TextContent, Tool

from app.mcp.context import get_base_url, get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    ToolError,
    body_schema,
    bool_arg,
    page_args,
    principal,
    text_arg,
    without,
)
from app.mcp.tools._changes import changes_arg
from app.mcp.validators import parse_body, validate_int_range, validate_uuid
from app.schemas.admin_agent_schema import AdminAgentReason, AdminAgentUpdate
from app.schemas.agent_run_schema import RUNS_KEPT
from app.services.core.admin_agent_core_service import (
    AdminAgentCoreService,
    AgentAction,
)
from app.services.core.agent_install_core_service import AgentInstallCoreService

_AGENT_ID = {"agent_id": {"type": "string", "description": "Agent UUID"}}
_ONE_AGENT: dict[str, Any] = {
    "type": "object",
    "properties": _AGENT_ID,
    "required": ["agent_id"],
}
_ONE_AGENT_AND_REASON: dict[str, Any] = {
    "type": "object",
    "properties": {
        **_AGENT_ID,
        "reason": {
            "type": "string",
            "maxLength": 500,
            "description": "Why; shown with the agent's status",
        },
    },
    "required": ["agent_id"],
}

TOOLS: list[Tool] = [
    Tool(
        name="get_agent_install",
        description=(
            "How to put an agent on another machine or site: a whole compose.yml "
            "(`compose`) with this release's image, the server's address, host "
            "networking and the data volume, and the steps around it. It never holds a "
            "registration key: an admin makes one (create_registration_key), and it is "
            "written into the file on that machine in place of the one shown."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "server_url": {
                    "type": "string",
                    "maxLength": 300,
                    "description": (
                        "The server's address as the new machine reaches it, such as "
                        "https://swirl.example.com. Defaults to the address this call "
                        "was made to."
                    ),
                },
                "agent_name": {
                    "type": "string",
                    "maxLength": 255,
                    "description": "The agent's id. Defaults to its machine's name.",
                },
            },
        },
    ),
    Tool(
        name="list_agents",
        description=(
            "One page of agents: their status, last heartbeat, version and tags. "
            "Archived agents only with archived=true."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "search": {
                    "type": "string",
                    "maxLength": 255,
                    "description": "Match the agent's name, hostname or address",
                },
                "archived": {"type": "boolean", "description": "List archived agents"},
                "exclude_pending": {
                    "type": "boolean",
                    "description": "Leave out agents awaiting approval",
                },
            },
        },
    ),
    Tool(
        name="get_agent",
        description="One agent: its status, approval, last heartbeat and self-metrics.",
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="get_agent_runs",
        description=(
            "When an agent ran and how each run ended: `stopped` (it said that it was "
            "stopping), `silent` (it did not: killed, or its host or network down) or "
            "`unknown` (it was held out meanwhile: paused, disabled, archived, rejected "
            "or its key revoked; or the server was being upgraded), newest first, with "
            "its average uptime and the share of runs that stopped cleanly."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_AGENT_ID,
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": RUNS_KEPT,
                    "default": 50,
                    "description": "How many runs to list; the figures are of all kept",
                },
            },
            "required": ["agent_id"],
        },
    ),
    Tool(
        name="update_agent",
        description=(
            "Change an agent's name, tags or configuration: `changes` is the same "
            "body as PATCH /api/v1/admin/agents/{id}, and a field left out is "
            "unchanged. `tags` replaces the whole list, so send the ones to keep "
            "too. `depends_on_check_id` names a check of the agent's connection that "
            "another agent runs: while it, or a check above it, is down, the alert that "
            "this agent is offline is held back; null clears it. A name or tags that bring a synthetic check onto the agent, or "
            "take one off it, need an admin's token that grants checks:admin."
        ),
        inputSchema={
            "type": "object",
            "properties": {**_AGENT_ID, "changes": body_schema(AdminAgentUpdate)},
            "required": ["agent_id", "changes"],
        },
    ),
    Tool(
        name="approve_agent",
        description=(
            "Admit a pending or rejected agent: it fetches its own key and starts "
            "running its checks. One whose key was revoked cannot be: its install "
            "registers again as a new agent. An agent a synthetic check already "
            "reaches is an admin's to approve."
        ),
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="reject_agent",
        description=(
            "Refuse a pending agent: it runs nothing until it is approved. Its "
            "waiting jobs fail."
        ),
        inputSchema=_ONE_AGENT_AND_REASON,
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="pause_agent",
        description=(
            "Stop an active agent for a while: it runs no checks and its running "
            "jobs fail, until resume_agent."
        ),
        inputSchema=_ONE_AGENT_AND_REASON,
    ),
    Tool(
        name="resume_agent",
        description="Start a paused agent again.",
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="disable_agent",
        description=(
            "Turn an agent off: it runs no checks and its running jobs fail, until "
            "enable_agent. Use this, not delete_agent, to keep a live install out: "
            "a deleted agent that still runs registers again."
        ),
        inputSchema=_ONE_AGENT_AND_REASON,
    ),
    Tool(
        name="enable_agent",
        description="Turn a disabled agent on again.",
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="archive_agent",
        description=(
            "Retire an agent: it gets no checks, while it and its history are kept. "
            "restore_agent brings it back."
        ),
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="restore_agent",
        description=(
            "Bring an archived agent back, as disabled: enable_agent starts it."
        ),
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="force_reload_agent",
        description="Make an agent fetch its checks again on its next sync.",
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="delete_agent",
        description=(
            "Delete an agent, its checks and all their results, for good, in the "
            "background. A replicate or distribute check it owns stops on the other "
            "agents that run it too, and other agents' checks that depend on its "
            "checks move up. Returns the queued job: read its outcome with "
            "get_maintenance_job. An agent that owns a synthetic check is an "
            "admin's to delete."
        ),
        inputSchema=_ONE_AGENT,
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="create_agent_key",
        description=(
            "A first key for an approved agent that has none. The key is in this "
            "answer alone and cannot be read again. An approved agent fetches its "
            "own key, so this is rarely needed."
        ),
        inputSchema=_ONE_AGENT,
    ),
    Tool(
        name="regenerate_agent_key",
        description=(
            "Replace an approved agent's key: the old one stops working now and its "
            "running jobs fail. An active agent recovers a new key by itself; one "
            "that is not active, or whose recovery secret a revoke voided, cannot. "
            "The key is in this answer alone and cannot be read again."
        ),
        inputSchema=_ONE_AGENT,
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="revoke_agent_key",
        description=(
            "End an install's access: its key and its recovery secret stop working "
            "now, and it registers again as a new agent for someone to approve. "
            "This cannot be undone."
        ),
        inputSchema=_ONE_AGENT,
        annotations=DESTRUCTIVE,
    ),
]


async def handle_list_agents(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminAgentCoreService.list_agents(
            get_db(),
            page=page,
            per_page=per_page,
            search=text_arg(arguments.get("search"), "search", max_length=255),
            archived=bool_arg(arguments.get("archived"), "archived", default=False),
            exclude_pending=bool_arg(
                arguments.get("exclude_pending"), "exclude_pending", default=False
            ),
        )
    )


async def handle_get_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminAgentCoreService.get_agent(
            get_db(), validate_uuid(arguments.get("agent_id"), "agent_id")
        )
    )


async def handle_get_agent_runs(arguments: dict[str, Any]) -> list[TextContent]:
    agent_id = validate_uuid(arguments.get("agent_id"), "agent_id")
    return json_response(
        await AdminAgentCoreService.get_runs(
            get_db(),
            agent_id,
            limit=validate_int_range(
                arguments.get("limit"),
                "limit",
                default=50,
                minimum=1,
                maximum=RUNS_KEPT,
            ),
        )
    )


async def handle_update_agent(arguments: dict[str, Any]) -> list[TextContent]:
    agent_id = validate_uuid(arguments.get("agent_id"), "agent_id")
    data = changes_arg(AdminAgentUpdate, arguments)
    return json_response(
        await AdminAgentCoreService.update_agent(
            get_db(), agent_id, data, actor_is_admin=principal().actor_is_admin
        )
    )


async def _act(
    arguments: dict[str, Any],
    action: AgentAction,
    data: AdminAgentReason | None = None,
) -> list[TextContent]:
    return json_response(
        await AdminAgentCoreService.act(
            get_db(),
            validate_uuid(arguments.get("agent_id"), "agent_id"),
            action,
            data,
            actor_is_admin=principal().actor_is_admin,
        )
    )


def _reason(arguments: dict[str, Any]) -> AdminAgentReason:
    return parse_body(AdminAgentReason, without(arguments, "agent_id"))


async def handle_approve_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "approve")


async def handle_reject_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "reject", _reason(arguments))


async def handle_pause_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "pause", _reason(arguments))


async def handle_resume_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "resume")


async def handle_disable_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "disable", _reason(arguments))


async def handle_enable_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "enable")


async def handle_archive_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "archive")


async def handle_restore_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "restore")


async def handle_force_reload_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return await _act(arguments, "force-reload")


async def handle_delete_agent(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminAgentCoreService.enqueue_delete(
            get_db(),
            principal().user.id,
            validate_uuid(arguments.get("agent_id"), "agent_id"),
            actor_is_admin=principal().actor_is_admin,
        )
    )


async def handle_create_agent_key(arguments: dict[str, Any]) -> list[TextContent]:
    agent_id = validate_uuid(arguments.get("agent_id"), "agent_id")
    try:
        key = await AdminAgentCoreService.generate_key(get_db(), agent_id)
    except ValueError as e:
        # The agent has a key already: the admin route answers it 400, in these words.
        raise ToolError(str(e)) from e
    return json_response(key)


async def handle_regenerate_agent_key(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminAgentCoreService.regenerate_key(
            get_db(), validate_uuid(arguments.get("agent_id"), "agent_id")
        )
    )


async def handle_revoke_agent_key(arguments: dict[str, Any]) -> list[TextContent]:
    agent_id = validate_uuid(arguments.get("agent_id"), "agent_id")
    await AdminAgentCoreService.revoke_key(get_db(), agent_id)
    # The admin route answers 204, with no body; an agent is told what was done.
    return json_response({"agent_id": agent_id, "revoked": True})


async def handle_get_agent_install(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        AgentInstallCoreService.install(
            get_base_url(),
            server_url=text_arg(
                arguments.get("server_url"), "server_url", max_length=300
            ),
            agent_name=text_arg(
                arguments.get("agent_name"), "agent_name", max_length=255
            ),
        )
    )


HANDLERS = {
    "get_agent_install": handle_get_agent_install,
    "list_agents": handle_list_agents,
    "get_agent": handle_get_agent,
    "get_agent_runs": handle_get_agent_runs,
    "update_agent": handle_update_agent,
    "approve_agent": handle_approve_agent,
    "reject_agent": handle_reject_agent,
    "pause_agent": handle_pause_agent,
    "resume_agent": handle_resume_agent,
    "disable_agent": handle_disable_agent,
    "enable_agent": handle_enable_agent,
    "archive_agent": handle_archive_agent,
    "restore_agent": handle_restore_agent,
    "force_reload_agent": handle_force_reload_agent,
    "delete_agent": handle_delete_agent,
    "create_agent_key": handle_create_agent_key,
    "regenerate_agent_key": handle_regenerate_agent_key,
    "revoke_agent_key": handle_revoke_agent_key,
}
