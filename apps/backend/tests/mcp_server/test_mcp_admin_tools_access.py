"""Who may call the admin-only tools: users, settings, registration keys, scheduler.

Each tool is held to the admin API route it stands for: the same token is sent to
both, and the tool refuses exactly the tokens its route refuses. A refused token does
not see the tool listed, and its call never reaches the tool.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.core.admin_openapi import ADMIN_API_PREFIX, ADMIN_OPENAPI_PATH
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.mcp.formatting import json_response
from app.mcp.tools import (
    ALL_TOOLS,
    HANDLERS,
    registration_keys,
    scheduler,
    users,
)
from app.mcp.tools import settings as settings_tools
from app.models.enum_model import ApiTokenAccess
from app.services.core.api_token_core_service import ACCESS_SCOPES
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ID = str(uuid4())
_USER = f"/users/{ID}"
_KEY = f"/registration-keys/{ID}"
_SETTING = "/settings/check.default_interval"
_JOB = "/scheduler/jobs/no_such_job"

# Each tool's admin API route. The bodies and ids name nothing that exists, so a call
# the route lets through changes nothing.
ROUTES: dict[str, tuple[str, str, dict[str, Any] | None]] = {
    "list_users": ("GET", "/users", None),
    "get_user": ("GET", _USER, None),
    "create_user": ("POST", "/users", {}),
    "update_user": ("PATCH", _USER, {}),
    "delete_user": ("DELETE", _USER, None),
    "reset_user_password": ("POST", f"{_USER}/reset-password", {"new_password": "x"}),
    "unlock_user": ("POST", f"{_USER}/unlock", None),
    "list_settings": ("GET", "/settings", None),
    "get_setting": ("GET", _SETTING, None),
    "set_setting": ("PUT", _SETTING, {"value": 30}),
    "reset_setting": ("POST", f"{_SETTING}/reset", None),
    "create_metrics_token": ("POST", "/settings/metrics-token", None),
    "list_registration_keys": ("GET", "/registration-keys", None),
    "get_registration_key": ("GET", _KEY, None),
    "create_registration_key": ("POST", "/registration-keys", {}),
    "revoke_registration_key": ("POST", f"{_KEY}/revoke", None),
    "list_scheduler_jobs": ("GET", "/scheduler/jobs", None),
    "get_scheduler_job": ("GET", _JOB, None),
    "get_scheduler_job_history": ("GET", f"{_JOB}/history", None),
    "enable_scheduler_job": ("POST", f"{_JOB}/enable", None),
    "disable_scheduler_job": ("POST", f"{_JOB}/disable", None),
    "run_scheduler_job": ("POST", f"{_JOB}/run", None),
    "reset_scheduler_job": ("POST", f"{_JOB}/reset", None),
}
READS = {name for name, (method, _, _) in ROUTES.items() if method == "GET"}

_READ = ACCESS_SCOPES[ApiTokenAccess.READ]
_WRITE = ACCESS_SCOPES[ApiTokenAccess.WRITE]


def test_every_admin_only_tool_is_held_to_a_route() -> None:
    mine = {
        tool.name
        for module in (users, settings_tools, registration_keys, scheduler)
        for tool in module.TOOLS
    }
    assert mine == set(ROUTES)


@pytest.mark.parametrize(
    ("role", "scopes", "allowed"),
    [
        ("viewer", ["*"], set()),
        ("editor", ["*"], set()),
        ("admin", _READ, READS),
        ("admin", _WRITE, READS),
        ("admin", ["checks:*", "agents:*"], set()),
        ("admin", ["*"], set(ROUTES)),
    ],
    ids=["viewer", "editor", "admin-read", "admin-write", "admin-other", "admin-full"],
)
async def test_a_tool_refuses_the_tokens_its_route_refuses(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    scopes: list[str],
    allowed: set[str],
) -> None:
    reached: list[str] = []

    def _records(name: str) -> Any:
        async def handler(arguments: dict[str, Any]) -> Any:
            reached.append(name)
            return json_response({})

        return handler

    for name in ROUTES:
        monkeypatch.setitem(HANDLERS, name, _records(name))
    _, token = await user_with_token(db, role, scopes)
    limiter.reset()
    through_api: set[str] = set()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {token}"},
    ) as api:
        for name, (method, path, body) in ROUTES.items():
            response = await api.request(
                method, f"{ADMIN_API_PREFIX.rstrip('/')}{path}", json=body
            )
            assert response.status_code not in {401, 405, 429}, response.text
            if response.status_code != 403:
                through_api.add(name)
    limiter.reset()
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        listed = await caller.tools()
        for name in ROUTES:
            failed, text = await caller.call(name)
            assert failed is (name not in allowed), (name, text)
            if failed:
                assert text.startswith(f"FORBIDDEN: Tool {name} requires"), text

    assert through_api == allowed
    assert listed & set(ROUTES) == allowed
    assert set(reached) == allowed


def test_a_tool_that_destroys_or_replaces_says_so_to_the_client() -> None:
    marked = {
        tool.name
        for tool in ALL_TOOLS
        if tool.name in ROUTES
        and tool.annotations is not None
        and tool.annotations.destructiveHint
    }
    assert marked == {
        "delete_user",
        "reset_user_password",
        "revoke_registration_key",
        "create_metrics_token",
        "reset_setting",
    }


def _refs(node: Any) -> list[str]:
    if isinstance(node, dict):
        own = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
        return own + [ref for item in node.values() for ref in _refs(item)]
    if isinstance(node, list):
        return [ref for item in node for ref in _refs(item)]
    return []


def test_every_reference_in_a_tool_s_schema_leads_somewhere() -> None:
    dangling = [
        (tool.name, ref)
        for tool in ALL_TOOLS
        if tool.name in ROUTES
        for ref in _refs(tool.inputSchema)
        if ref.removeprefix("#/$defs/") not in tool.inputSchema.get("$defs", {})
    ]
    assert dangling == []


def test_a_registration_key_tool_says_the_key_is_for_agents() -> None:
    for tool in registration_keys.TOOLS:
        assert "monitoring agents" in (tool.description or ""), tool.name
        assert "not an API token" in (tool.description or ""), tool.name


async def test_whoami_and_the_instructions_name_the_admin_api_and_its_document(
    db: AsyncSession,
) -> None:
    _, token = await user_with_token(db, "viewer", ["checks:read"])
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        who = await caller.ok("whoami")
        hello = await caller.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )

    served_at = str(app.url_path_for("api.admin.openapi.show"))
    assert served_at == ADMIN_OPENAPI_PATH
    assert who["admin_api"]["path"] == "/api/v1/admin/"
    assert who["admin_api"]["openapi_path"] == served_at
    assert served_at in hello["instructions"]
