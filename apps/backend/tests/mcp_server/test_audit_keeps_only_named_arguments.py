"""The audit row of a call keeps no value the tool's own schema does not name."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.mcp.tools import ALL_TOOLS
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.mcp_audit_core_service import (
    audited_arguments,
    masked_arguments,
)
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

SECRET = "example-hidden-word"

# A tool, and what a client calls it with that keeps no secret out of the row's sight.
SLIPS: dict[str, tuple[str, dict[str, Any]]] = {
    # The documented shapes.
    "provider config": (
        "create_notification_provider",
        {"config": {"smtp_username": SECRET}},
    ),
    "password": ("create_user", {"username": "bob", "password": SECRET}),
    # The provider's fields beside its name, not under `config`.
    "smtp username unnested": (
        "create_notification_provider",
        {"provider_type": "email", "smtp_username": SECRET},
    ),
    "username unnested": (
        "create_notification_provider",
        {"provider_type": "email", "username": SECRET},
    ),
    "username in changes": (
        "update_notification_provider",
        {"changes": {"username": SECRET}},
    ),
    "custom body unnested": (
        "create_notification_provider",
        {"request_body_custom": {"routing": SECRET}},
    ),
    "custom body text unnested": (
        "create_notification_provider",
        {"request_body_custom": f'{{"routing": "{SECRET}"}}'},
    ),
    "webhook url as config_url": (
        "create_notification_provider",
        {"config_url": f"https://hooks.example.test/x/{SECRET}"},
    ),
    "webhook url as url": (
        "create_notification_provider",
        {"url": f"https://hooks.example.test/services/{SECRET}"},
    ),
    "webhook url as webhook_url": (
        "create_notification_provider",
        {"webhook_url": f"https://ha.lan/api/w/{SECRET}"},
    ),
    "headers misnamed": (
        "create_notification_provider",
        {"headers": {"X-Custom": SECRET}},
    ),
    "connectionString": (
        "create_check",
        {"connectionString": f"postgresql://mon:{SECRET}/a@db/app"},
    ),
    "dsn": ("create_check", {"dsn": f"postgresql://mon:{SECRET}/a@db/app"}),
    "script camelCase": (
        "create_check",
        {"scriptCode": f'page.fill("#pw", "{SECRET}")'},
    ),
    "script camelCase in changes": (
        "update_check",
        {"changes": {"scriptCode": f'page.fill("#pw", "{SECRET}")'}},
    ),
    "changes as text": ("update_check", {"changes": f"pin={SECRET}"}),
    "a number": ("create_check", {"pin": 48151623}),
    "targets list": (
        "bulk_create_checks",
        {"targets": [f"postgresql://mon:{SECRET}/a@db/app"]},
    ),
    "import entry": (
        "import_checks",
        {"checks": [{"connection_string": f"mysql://m:{SECRET}/x@db/a"}]},
    ),
    "import entry misnamed": (
        "import_checks",
        {"checks": [{"name": "a", "connectionString": f"mysql://m:{SECRET}/x@db/a"}]},
    ),
    "import as text": (
        "import_checks",
        {"checks": json.dumps([{"connection_string": f"mysql://m:{SECRET}/x@db/a"}])},
    ),
    "import as text twice": (
        "import_checks",
        {"checks": json.dumps(json.dumps([{"password": SECRET}]))},
    ),
    "import as yaml": (
        "import_checks",
        {"checks": f"- name: a\n  password: {SECRET}"},
    ),
    "script in import text": (
        "import_checks",
        {"checks": json.dumps([{"script_code": f'page.fill("#pw", "{SECRET}")'}])},
    ),
    "generated setting": (
        "set_setting",
        {"setting": "metrics.bearer_token", "value": SECRET},
    ),
    "setting under another name": (
        "set_setting",
        {"settings": {"metrics.bearer_token": SECRET}},
    ),
    "agent selector": ("create_check", {"agent_selector": {"token": SECRET}}),
    "a tool there is none of": ("make_provider", {"note": SECRET}),
}
SCHEMAS = {tool.name: tool.inputSchema for tool in ALL_TOOLS}


@pytest.mark.unit
@pytest.mark.parametrize(("tool", "arguments"), SLIPS.values(), ids=SLIPS.keys())
def test_no_credential_reaches_the_row(tool: str, arguments: dict[str, Any]) -> None:
    kept = audited_arguments(arguments, SCHEMAS.get(tool, {}))
    assert list(kept) == list(arguments)
    assert SECRET not in json.dumps(kept), kept
    assert "48151623" not in json.dumps(kept), kept
    # A read masks the row again, and shows the same.
    assert masked_arguments(kept) == kept


@pytest.mark.unit
def test_a_misnamed_argument_is_kept_by_its_name_and_size() -> None:
    sent = {
        "display_name": "db",
        "dsn": "postgresql://db/app",
        "opts": {"a": 1, "b": 2},
        "on": True,
    }
    assert audited_arguments(sent, SCHEMAS["create_check"]) == {
        "display_name": "db",
        "dsn": "<not an argument of the tool: 19 characters>",
        "opts": "<not an argument of the tool: 2 entries>",
        "on": "<not an argument of the tool: a number or flag>",
    }


WELL_FORMED: dict[str, dict[str, Any]] = {
    "create_check": {
        "agent_id": "a",
        "display_name": "web",
        "check_type": "http",
        "target": "https://site.example.test/health",
        "tags": ["prod"],
        "expected_status": 200,
        "agent_selector": {"tags": ["eu"]},
        "retry_attempts": None,
    },
    "update_check": {
        "check_id": "a",
        "changes": {"add_tags": ["fn-web"], "interval_seconds": 60},
    },
    "create_alert": {
        "name": "down",
        "trigger_type": "status_change",
        "trigger_config": {"consecutive_failures": 3, "check_filters": {"tags": ["x"]}},
        "notification_provider_ids": ["p"],
    },
    "create_status_page": {
        "name": "Ops",
        "slug": "ops",
        "items": [
            {"type": "check", "check_id": "c"},
            {"type": "group", "name": "Web", "filter": {"tags": ["web"]}},
        ],
    },
    "import_checks": {
        "agent_id": "a",
        "mode": "skip",
        "checks": [{"name": "web", "check_type": "http", "target": "https://a.test"}],
    },
    "create_job": {
        "job_type": "network_scan",
        "agent_id": "a",
        "params": {"subnet": "192.0.2.0/24", "ports": [22, 80]},
    },
    "set_setting": {"setting": "database.retention_days", "value": 30},
}


@pytest.mark.unit
@pytest.mark.parametrize("tool", WELL_FORMED)
def test_a_well_formed_call_stays_readable(tool: str) -> None:
    sent = WELL_FORMED[tool]
    if tool != "set_setting":
        assert audited_arguments(sent, SCHEMAS[tool]) == sent
    assert audited_arguments(sent, SCHEMAS[tool]) == masked_arguments(sent)


@pytest.mark.integration
@pytest.mark.parametrize("nested", [True, False], ids=["nested", "unnested"])
async def test_a_refused_provider_call_keeps_no_smtp_token(
    db: AsyncSession, nested: bool
) -> None:
    """Postmark, Mailgun and others take the API token as the SMTP username."""
    fields = {"hostname": "smtp.example.test", "port": 587, "username": SECRET}
    arguments: dict[str, Any] = {"provider_type": "email", "friendly_name": "Mail"}
    arguments |= {"config": fields} if nested else fields
    _, token = await user_with_token(db, "admin", ["*:*"])
    async with mcp_http() as http:
        await McpCaller(http, token).refused(
            "create_notification_provider", **arguments
        )
    db.expire_all()
    row = (await db.scalars(select(MCPToolCall))).one()
    assert SECRET not in json.dumps(row.arguments), row.arguments
