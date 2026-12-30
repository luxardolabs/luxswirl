"""MCP tool registry — assembles definitions and handlers from the family modules.

Port of LuxWX's `app/mcp/tools/__init__.py`. Each module holds one family's tools
(TOOLS) and their handlers (HANDLERS); `list_tools` filters them per token by the
authorization registry, and a tool missing from it is never callable.
"""

from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from mcp.types import ImageContent, TextContent, Tool

from app.mcp.tools import (
    agents,
    alerting,
    alerts,
    check_bulk,
    check_runs,
    checks,
    heartbeat_activity,
    heartbeat_groups,
    heartbeats,
    insights,
    jobs,
    maintenance_windows,
    meta,
    notifications,
    registration_keys,
    scheduler,
    settings,
    shared_scripts,
    status_pages,
    stored_secrets,
    summary_reports,
    users,
)
from app.mcp.tools._base import ToolError, text_arg

_MODULES = [
    meta,
    insights,
    checks,
    check_runs,
    check_bulk,
    heartbeat_groups,
    heartbeats,
    heartbeat_activity,
    agents,
    alerting,
    alerts,
    maintenance_windows,
    summary_reports,
    notifications,
    jobs,
    status_pages,
    users,
    settings,
    registration_keys,
    stored_secrets,
    shared_scripts,
    scheduler,
]

ALL_TOOLS: list[Tool] = []
for _mod in _MODULES:
    ALL_TOOLS.extend(_mod.TOOLS)

# What a tool answers: text, and an image beside it when there is one to look at.
ToolAnswer = Sequence[TextContent | ImageContent]
ToolHandler = Callable[[dict[str, Any]], Coroutine[Any, Any, ToolAnswer]]

HANDLERS: dict[str, ToolHandler] = {}
for _mod in _MODULES:
    HANDLERS.update(_mod.HANDLERS)

__all__ = [
    "ALL_TOOLS",
    "HANDLERS",
    "ToolAnswer",
    "ToolError",
    "ToolHandler",
    "text_arg",
]
