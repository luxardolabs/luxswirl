"""A secret a client puts in the wrong place of a tool never reaches the audit
row, through the arguments or the error the call is recorded with."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.mcp.tools import ALL_TOOLS
from app.models.mcp_tool_call_model import MCPToolCall
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "example-hidden-word"
NUMBER = 48151623
DSN = f"postgresql://mon:{SECRET}/a@db/app"

PROVIDER = {"provider_type": "email", "friendly_name": "Mail"}
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("create_notification_provider", {**PROVIDER, "config": {"password": NUMBER}}),
    ("create_notification_provider", {**PROVIDER, "config": {"password": [SECRET]}}),
    ("create_notification_provider", {**PROVIDER, "config": [SECRET]}),
    (
        "create_notification_provider",
        {**PROVIDER, "config": json.dumps({"password": SECRET})},
    ),
    (
        "create_notification_provider",
        {
            "provider_type": "webhook",
            "friendly_name": "w",
            "config": {"post_url": f"ftp://h/{SECRET}"},
        },
    ),
    (
        "create_notification_provider",
        {
            "provider_type": "webhook",
            "friendly_name": "w",
            "config": {
                "post_url": f"https://h.example.test/{SECRET}",
                "additional_headers": {"X-A": f"{SECRET}\r\n"},
            },
        },
    ),
    (
        "create_notification_provider",
        {
            "provider_type": "webhook",
            "friendly_name": "w",
            "config": {
                "post_url": f"https://h.example.test/{SECRET}",
                "additional_headers": f"X-A: {SECRET}",
            },
        },
    ),
    ("create_user", {"username": "bob", "password": NUMBER, "role": "admin"}),
    ("create_user", {"username": "bob", "password": SECRET, "role": "nope"}),
    ("create_user", {"username": "bob", "password": "x", "role": "admin"}),
    ("reset_user_password", {"user_id": "x", "password": SECRET}),
    (
        "create_check",
        {"connection_string": {"password": SECRET}, "check_type": "mysql"},
    ),
    (
        "create_check",
        {"check_type": "mysql", "target": DSN, "display_name": "d", "agent_id": "a"},
    ),
    (
        "create_check",
        {
            "check_type": "tcp",
            "target": DSN,
            "display_name": "d",
            "agent_id": "00000000-0000-4000-8000-000000000000",
        },
    ),
    (
        "create_check",
        {
            "check_type": "synthetic",
            "script_code": [SECRET],
            "target": "https://a.test",
        },
    ),
    (
        "create_check",
        {
            "check_type": "synthetic",
            "script_code": f"password = '{SECRET}'\nimport os",
            "target": "https://a.test",
            "display_name": "d",
            "agent_id": "00000000-0000-4000-8000-000000000000",
        },
    ),
    (
        "update_check",
        {"check_id": "00000000-0000-4000-8000-000000000000", "changes": [SECRET]},
    ),
    (
        "import_checks",
        {"agent_id": "00000000-0000-4000-8000-000000000000", "checks": [SECRET]},
    ),
    (
        "import_checks",
        {
            "agent_id": "00000000-0000-4000-8000-000000000000",
            "checks": [
                {
                    "name": "a",
                    "check_type": "mysql",
                    "target": 1,
                    "connection_string": DSN,
                }
            ],
        },
    ),
    (
        "bulk_create_checks",
        {
            "agent_id": "00000000-0000-4000-8000-000000000000",
            "targets": [{"url": f"mysql://u:{SECRET}/x@h/d"}],
        },
    ),
    ("set_setting", {"setting": "metrics.bearer_token", "value": SECRET}),
    ("set_setting", {"setting": "metrics.bearer_token", "value": NUMBER}),
    ("set_setting", {"setting": "metrics.bearer_token", "value": {"a": SECRET}}),
    ("set_setting", {"setting": "no.such", "value": SECRET}),
    (
        "create_alert",
        {"name": "a", "trigger_type": "status_change", "trigger_config": SECRET},
    ),
    (
        "create_alert",
        {
            "name": "a",
            "trigger_type": "status_change",
            "trigger_config": {"api_key": SECRET},
        },
    ),
    (
        "create_job",
        {
            "job_type": "network_scan",
            "agent_id": "00000000-0000-4000-8000-000000000000",
            "params": SECRET,
        },
    ),
    (
        "create_job",
        {
            "job_type": "network_scan",
            "agent_id": "00000000-0000-4000-8000-000000000000",
            "params": {"password": SECRET},
        },
    ),
]


@pytest.mark.parametrize("n", range(len(CALLS)))
async def test_no_misplaced_secret_reaches_the_row(db: AsyncSession, n: int) -> None:
    tool, arguments = CALLS[n]
    assert tool in {t.name for t in ALL_TOOLS}, tool
    _, token = await user_with_token(db, "admin", ["*:*"])
    async with mcp_http() as http:
        await McpCaller(http, token).call(tool, **arguments)
    db.expire_all()
    row = (await db.scalars(select(MCPToolCall))).one()
    seen = json.dumps(row.arguments) + str(row.error_message)
    assert SECRET not in seen
    assert str(NUMBER) not in seen
