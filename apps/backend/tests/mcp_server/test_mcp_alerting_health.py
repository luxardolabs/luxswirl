"""An assistant sets alerting up, asks whether anybody would be told, and gives the
address outside, over MCP alone and within its token."""

from __future__ import annotations

import pytest
from app.models.mcp_tool_call_model import MCPToolCall
from fixtures.factories import make_agent, make_check, make_notification_provider
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.platform import minutes_ago
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_an_assistant_sets_alerting_up_and_asks_whether_it_works(
    db: AsyncSession,
) -> None:
    agent = make_agent(last_seen=minutes_ago(0))
    provider = make_notification_provider(last_test_at=minutes_ago(1))
    db.add_all([agent, provider])
    await db.flush()
    db.add(make_check(agent_id=agent.id))
    _, token = await user_with_token(db, "editor", ["*"])
    async with mcp_http() as http:
        editor = McpCaller(http, token)
        before = await editor.ok("alerting_health")
        made = await editor.ok(
            "add_starter_alerts", notification_provider_ids=[str(provider.id)]
        )
        after = await editor.ok("alerting_health")
        (itself,) = (await editor.ok("list_platform_alerts"))["items"]
        checks_only = await editor.ok("list_alerts")
        off = await editor.ok(
            "update_platform_alert",
            alert_id=itself["id"],
            changes={"is_enabled": False},
        )
        wrong = await editor.refused("snooze_platform_problem", problem_id="x")
        address = await editor.refused("set_outside_watch", url="https://a.example/x")

    assert not before["in_order"]
    assert len(made["made"]) == 5
    assert after["in_order"], after["needs_a_look"]
    assert len(checks_only["items"]) == 4
    assert off["is_enabled"] is False
    assert "problem_id" in wrong
    assert address.startswith("FORBIDDEN:")


async def test_the_outside_address_is_kept_in_no_audit_row(db: AsyncSession) -> None:
    _, token = await user_with_token(db, "admin", ["*"])
    async with mcp_http() as http:
        admin = McpCaller(http, token)
        state = await admin.ok(
            "set_outside_watch", url="https://hc.example.com/s3cret-check"
        )
        health = await admin.ok("alerting_health")
        await admin.call("delete_outside_watch")
    assert state["address"] == "https://hc.example.com"
    assert "s3cret" not in str(health)
    rows = (await db.scalars(select(MCPToolCall))).all()
    assert len(rows) == 3
    assert "s3cret" not in str([row.arguments for row in rows])
