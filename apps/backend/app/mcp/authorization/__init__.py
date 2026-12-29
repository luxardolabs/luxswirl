"""MCP authorization layer.

Ported from LuxWX's `app/mcp/authorization/` (itself from LuxPM's
`app/core/authorization/`). The scope vocabulary is shared with the admin API and
lives in `app/core/authorization`:

- `registry.py` — every tool → (required scopes, role); unregistered = DENY
- `gates.py`    — `authorize_tool_call()`, the single chokepoint before dispatch
- `errors.py`   — typed denials
"""

from app.mcp.authorization.errors import AuthorizationError
from app.mcp.authorization.gates import (
    authorize_prompt,
    authorize_resource,
    authorize_tool_call,
    may_call,
    may_read_resource,
    may_use_prompt,
    require_tool_scope,
)
from app.mcp.authorization.registry import (
    META_TOOLS,
    PROMPT_TOOLS,
    REGISTRY,
    RESOURCE_TOOLS,
    ToolGate,
    get_gate,
    is_meta_tool,
    registered_tools,
)

__all__ = [
    "META_TOOLS",
    "PROMPT_TOOLS",
    "REGISTRY",
    "RESOURCE_TOOLS",
    "AuthorizationError",
    "ToolGate",
    "authorize_prompt",
    "authorize_resource",
    "authorize_tool_call",
    "get_gate",
    "is_meta_tool",
    "may_call",
    "may_read_resource",
    "may_use_prompt",
    "registered_tools",
    "require_tool_scope",
]
