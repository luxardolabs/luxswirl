"""Every admin API operation has a tool of its own, so an agent on MCP alone can do all
a client of the admin API can: a route added without one fails here."""

from __future__ import annotations

from collections import Counter

from _route_table import iter_routes
from app.main import app
from app.mcp.authorization import META_TOOLS, REGISTRY
from fastapi.routing import APIRoute

ADMIN = "/api/v1/admin/"

# The tool of each operation not named after its handler (`admin_get_check` is
# `get_check`'s). The scheduler's handlers are named as the agent jobs' tools are.
RENAMED = {
    "admin_me": "whoami",
    "admin_generate_agent_key": "create_agent_key",
    "admin_generate_metrics_token": "create_metrics_token",
    "admin_bulk_modify_checks": "bulk_update_checks",
    "admin_export_agent_checks": "export_checks",
    "admin_import_agent_checks": "import_checks",
    "admin_list_check_results": "get_check_results",
    "admin_list_agent_jobs": "list_jobs",
    "admin_get_agent_job": "get_job",
    "admin_create_agent_job": "create_job",
    "admin_cancel_agent_job": "cancel_job",
    "admin_delete_agent_job": "delete_job",
    "admin_list_jobs": "list_scheduler_jobs",
    "admin_get_job": "get_scheduler_job",
    "admin_get_job_history": "get_scheduler_job_history",
    "admin_enable_job": "enable_scheduler_job",
    "admin_disable_job": "disable_scheduler_job",
    "admin_run_job": "run_scheduler_job",
    "admin_reset_job": "reset_scheduler_job",
    "admin_list_provider_types": "list_notification_provider_types",
    "admin_list_providers": "list_notification_providers",
    "admin_get_provider": "get_notification_provider",
    "admin_create_provider": "create_notification_provider",
    "admin_update_provider": "update_notification_provider",
    "admin_delete_provider": "delete_notification_provider",
    "admin_enable_provider": "enable_notification_provider",
    "admin_disable_provider": "disable_notification_provider",
    "admin_test_provider": "test_notification_provider",
}


def _tool_of_each_operation() -> dict[str, str]:
    """`METHOD /path` of each documented admin operation, and the tool it needs."""
    tools = {}
    for route, path in iter_routes(app.routes):
        if (
            isinstance(route, APIRoute)
            and path.startswith(ADMIN)
            and route.include_in_schema
        ):
            handler = route.endpoint.__name__
            for method in route.methods:
                tools[f"{method} {path}"] = RENAMED.get(
                    handler, handler.removeprefix("admin_")
                )
    return tools


def test_every_admin_operation_has_a_tool() -> None:
    tools = _tool_of_each_operation()
    assert len(tools) >= 98
    known = set(REGISTRY) | META_TOOLS
    assert {op: tool for op, tool in tools.items() if tool not in known} == {}


def test_no_two_operations_share_a_tool() -> None:
    shared = Counter(_tool_of_each_operation().values())
    assert [tool for tool, count in shared.items() if count > 1] == []
