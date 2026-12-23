"""The meta tool: who this token is, and what it may do (LuxPM's and LuxWX's `whoami`)."""

from typing import Any

from mcp.types import TextContent, Tool

from app.core.admin_openapi import ADMIN_API_PREFIX
from app.core.route_urls import route_path
from app.mcp.authorization import REGISTRY, may_call
from app.mcp.formatting import json_response
from app.mcp.tools._base import principal

TOOLS: list[Tool] = [
    Tool(
        name="whoami",
        description=(
            "Return this API token's effective access: its user and role, its scopes, "
            "and the tools it may call, with the address of the REST admin API and of "
            "its OpenAPI document. Call this first in a session to learn what this "
            "token can do."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
]


async def handle_whoami(arguments: dict[str, Any]) -> list[TextContent]:
    caller = principal()
    return json_response(
        {
            "user_id": caller.user.id,
            "username": caller.user.username,
            "role": caller.user.role,
            "token_id": caller.token_id,
            "token_name": caller.token_name,
            "token_expires_at": caller.token_expires_at,
            "scopes": list(caller.scopes),
            "tools": sorted(name for name in REGISTRY if may_call(caller, name)),
            "admin_api": {
                "path": ADMIN_API_PREFIX,
                "openapi_path": route_path("api.admin.openapi.show"),
                "use": (
                    "The same operations over REST, on this server's own host, with "
                    "this token as Authorization: Bearer. The OpenAPI document needs "
                    "the token too."
                ),
            },
        }
    )


HANDLERS = {"whoami": handle_whoami}
