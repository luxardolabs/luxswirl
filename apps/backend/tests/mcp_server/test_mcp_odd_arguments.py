"""An argument a tool cannot use is refused in words, never dropped."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.core.authorization.scopes import parse_scope_string
from app.services.core.agent_core_service import AgentCoreService
from fixtures.factories import make_agent
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("tool", "status"),
    [
        ("reject_agent", "pending"),
        ("pause_agent", "active"),
        ("disable_agent", "active"),
    ],
)
async def test_a_misnamed_reason_is_refused_as_the_route_refuses_it(
    db: AsyncSession, tool: str, status: str
) -> None:
    agent = make_agent(approval_status=status)
    db.add(agent)
    await db.flush()
    agent_id = agent.id
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        said = await mcp.refused(tool, {"agent_id": str(agent_id), "resaon": "upgrade"})
        kept = await AgentCoreService.get_agent(db, agent_id)
        done = await mcp.call(tool, {"agent_id": str(agent_id), "reason": "upgrade"})
    assert "resaon" in said
    assert kept.approval_status == status
    assert done["status_reason"] == "upgrade"


async def test_an_id_with_a_line_break_after_it_is_refused_by_name(
    db: AsyncSession,
) -> None:
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        said = await mcp.refused("get_agent", {"agent_id": f"{uuid4()}\n"})
    assert "Invalid UUID for agent_id" in said


@pytest.mark.parametrize("scope", ["checks:read\n", "*:*\n"])
def test_a_scope_with_a_line_break_after_it_is_no_scope(scope: str) -> None:
    with pytest.raises(ValueError, match="Invalid scope syntax"):
        parse_scope_string(scope)
