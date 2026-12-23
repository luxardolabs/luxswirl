"""No MCP tool reaches a synthetic check for a caller who may not change one."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from app.core import rate_limit
from app.models.check_model import Check
from fixtures.factories import make_agent, make_alert, make_check
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SCRIPT = "async def run(page):\n    await page.goto('https://a.test')\n"
# Tool -> its arguments, from the ids of what is stored.
ATTEMPTS: dict[str, tuple[str, Callable[[dict[str, str]], dict[str, Any]]]] = {
    "create": (
        "create_check",
        lambda i: {
            "agent_id": i["agent"],
            "display_name": "x",
            "check_type": "synthetic",
            "target": "https://a.test",
            "script_code": SCRIPT,
        },
    ),
    "retype": (
        "update_check",
        lambda i: {
            "check_id": i["plain"],
            "changes": {"check_type": "synthetic", "script_code": SCRIPT},
        },
    ),
    "retype as text": (
        "update_check",
        lambda i: {
            "check_id": i["plain"],
            "changes": json.dumps({"check_type": "synthetic", "script_code": SCRIPT}),
        },
    ),
    "clear script": (
        "update_check",
        lambda i: {"check_id": i["syn"], "changes": {"script_code": None}},
    ),
    "tag": (
        "update_check",
        lambda i: {"check_id": i["syn"], "changes": {"add_tags": ["x"]}},
    ),
    "detach parent": (
        "update_check",
        lambda i: {"check_id": i["syn"], "changes": {"depends_on_check_id": None}},
    ),
    "clone": (
        "clone_check",
        lambda i: {"check_id": i["syn"], "changes": {"agent_id": i["other"]}},
    ),
    "clone retyped": (
        "clone_check",
        lambda i: {
            "check_id": i["plain"],
            "changes": {
                "display_name": "y",
                "check_type": "synthetic",
                "script_code": SCRIPT,
            },
        },
    ),
    "disable": ("disable_check", lambda i: {"check_id": i["syn"]}),
    "enable": ("enable_check", lambda i: {"check_id": i["syn"]}),
    "delete": ("delete_check", lambda i: {"check_id": i["syn"]}),
    "bulk disable": (
        "bulk_disable_checks",
        lambda i: {"check_ids": [i["plain"], i["syn"]]},
    ),
    "bulk delete": ("bulk_delete_checks", lambda i: {"check_ids": [i["syn"]]}),
    "bulk move": (
        "bulk_update_checks",
        lambda i: {"check_ids": [i["syn"]], "agent_id": i["other"]},
    ),
    "bulk tag": (
        "bulk_update_checks",
        lambda i: {"check_ids": [i["syn"]], "add_tags": ["x"]},
    ),
    "bulk alert": (
        "bulk_update_checks",
        lambda i: {"check_ids": [i["syn"]], "alert_id": i["alert"]},
    ),
    "dependents": (
        "set_check_dependents",
        lambda i: {"check_id": i["plain"], "dependent_ids": [i["syn"]]},
    ),
    "alert checks": (
        "set_alert_checks",
        lambda i: {"alert_id": i["alert"], "check_ids": [i["syn"]]},
    ),
    "new alert": (
        "create_alert",
        lambda i: {
            "name": "n",
            "trigger_type": "status_change",
            "trigger_config": {"on_status": ["error"]},
            "check_ids": [i["syn"]],
        },
    ),
    "import": (
        "import_checks",
        lambda i: {
            "agent_id": i["agent"],
            "checks": [
                {
                    "name": "z",
                    "check_type": "synthetic",
                    "target": "https://a.test",
                    "script_code": SCRIPT,
                }
            ],
        },
    ),
    "retag into the selector": (
        "update_agent",
        lambda i: {"agent_id": i["other"], "changes": {"tags": ["web"]}},
    ),
    "retag out with null": (
        "update_agent",
        lambda i: {"agent_id": i["placed"], "changes": {"tags": None}},
    ),
    "approve a matching agent": ("approve_agent", lambda i: {"agent_id": i["pending"]}),
    "delete the owner": ("delete_agent", lambda i: {"agent_id": i["agent"]}),
    "export": ("export_checks", lambda i: {"agent_id": i["agent"]}),
}
ALLOWED_TO_ADMIN_READ_WRITE = {"export"}


async def _stored(db: AsyncSession) -> dict[str, str]:
    agent, other = make_agent(), make_agent()
    placed = make_agent(tags=["web"])
    pending = make_agent(tags=["web"], approval_status="pending")
    alert = make_alert()
    db.add_all([agent, other, placed, pending, alert])
    await db.flush()
    syn: dict[str, Any] = {
        "agent_id": agent.id,
        "check_type": "synthetic",
        "target": "https://a.test",
        "script_code": SCRIPT,
    }
    plain, own = make_check(agent_id=agent.id), make_check(**syn)
    by_selector = make_check(
        **syn, assignment_mode="replicate", agent_selector={"tags": ["web"]}
    )
    db.add_all([plain, own, by_selector])
    await db.flush()
    rows = {
        "agent": agent,
        "other": other,
        "placed": placed,
        "pending": pending,
        "alert": alert,
        "plain": plain,
        "syn": own,
    }
    return {name: str(row.id) for name, row in rows.items()}


async def _synthetics(db: AsyncSession) -> list[tuple[Any, ...]]:
    db.expire_all()
    rows = await db.scalars(
        select(Check).where(Check.check_type == "synthetic").order_by(Check.id)
    )
    return [(c.id, c.agent_id, c.enabled, tuple(c.tags or ())) for c in rows]


@pytest.mark.parametrize("attempt", ATTEMPTS)
@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_a_synthetic_check_is_out_of_reach(
    db: AsyncSession, attempt: str, role: str
) -> None:
    ids = await _stored(db)
    # An admin's token that lacks checks:admin, and an editor's that grants all.
    scopes = ["*:*"] if role == "editor" else ["*:read", "*:write"]
    _, token = await user_with_token(db, role, scopes)
    before = await _synthetics(db)
    tool, arguments = ATTEMPTS[attempt]
    async with mcp_http() as http:
        rate_limit.mcp_token_calls.reset()
        failed, text = await McpCaller(http, token).call(tool, **arguments(ids))
    if role == "admin" and attempt in ALLOWED_TO_ADMIN_READ_WRITE:
        return
    assert failed, text
    assert "the tool failed" not in text
    assert await _synthetics(db) == before


@pytest.mark.parametrize("attempt", ["tag", "bulk move", "retag into the selector"])
async def test_control_an_admin_with_the_scope_may(
    db: AsyncSession, attempt: str
) -> None:
    ids = await _stored(db)
    _, token = await user_with_token(db, "admin", ["*:*"])
    tool, arguments = ATTEMPTS[attempt]
    async with mcp_http() as http:
        await McpCaller(http, token).ok(tool, **arguments(ids))
