"""An argument a tool cannot use is refused in words, never dropped, and a blank
filter is no filter, as on the admin API."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.core.authorization.scopes import parse_scope_string
from app.mcp.tools import ALL_TOOLS
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select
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


async def test_every_tool_refuses_an_argument_its_schema_does_not_name(
    db: AsyncSession,
) -> None:
    """Named to the caller, and audited as any refused call is."""
    _, token = await make_mcp_token(db, "admin", ["*"])
    let_through = []
    async with mcp_client(token) as mcp:
        for tool in ALL_TOOLS:
            result = await mcp.rpc(
                "tools/call", {"name": tool.name, "arguments": {"no_such_thing": 1}}
            )
            said = result["content"][0]["text"]
            if not result["isError"] or "Unknown argument: 'no_such_thing'" not in said:
                let_through.append((tool.name, said[:80]))
    assert let_through == []
    audited = (await db.scalars(select(MCPToolCall))).all()
    assert {call.tool_name for call in audited} == {tool.name for tool in ALL_TOOLS}
    assert not any(call.success for call in audited)
    assert all("no_such_thing" in (call.error_message or "") for call in audited)


@pytest.mark.parametrize(
    ("tool", "beside"),
    [
        ("update_check", {"enabled": False}),
        ("clone_check", {"agent_id": str(uuid4())}),
    ],
)
async def test_a_field_sent_beside_changes_changes_nothing(
    db: AsyncSession, tool: str, beside: dict[str, Any]
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, description="before")
    db.add(check)
    await db.flush()
    agent_id, check_id = agent.id, check.id
    _, token = await make_mcp_token(db, "editor", ["*"])
    asked = {
        "check_id": str(check_id),
        "changes": {"display_name": "copy", "description": "after"},
    }
    async with mcp_client(token) as mcp:
        said = await mcp.refused(tool, {**asked, **beside})
        held = await CheckCoreService.list_checks_for_agent(db, agent_id)
        assert [(c.id, c.description) for c in held] == [(check_id, "before")]
        done = await mcp.call(tool, asked)
    assert next(iter(beside)) in said
    assert "changes" in said  # what the tool does take
    assert done["description"] == "after"


async def test_the_gate_answers_before_an_unknown_argument_does(
    db: AsyncSession,
) -> None:
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        said = await mcp.refused("delete_check", {"no_such_thing": 1})
    assert said.startswith("FORBIDDEN")
    assert "no_such_thing" not in said


async def test_many_long_unknown_arguments_are_answered_in_a_few_words(
    db: AsyncSession,
) -> None:
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        said = await mcp.refused("whoami", {f"{n}" + "x" * 5000: n for n in range(40)})
    assert "and 35 more" in said
    assert "takes: no arguments" in said
    assert len(said) < 1000


@pytest.mark.parametrize("name", ["search", "tag", "agent_id", "check_type", "status"])
async def test_a_blank_filter_is_no_filter(db: AsyncSession, name: str) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    db.add(make_check(agent_id=agent.id))
    await db.flush()
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        counted = await mcp.call("count_checks", {name: " "})
    assert counted["total"] == 1


async def test_a_blank_time_is_no_bound(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    asked = {"check_id": str(check.id), "since": " ", "until": " "}
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        assert (await mcp.call("get_check_results", asked))["total"] == 0


@pytest.mark.parametrize(
    "name",
    [
        "Authorization: Bearer hunter2hunter2hunter2",
        '{"name": "db", "password": "hunter2hunter2"}',
        "see " + "x" * 80 + " postgres://svc:hunter2hunter2@db.example.test/x",
    ],
    ids=["header", "document", "address past a cut"],
)
async def test_a_value_sent_as_a_name_is_kept_by_its_length_alone(
    db: AsyncSession, name: str
) -> None:
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        said = await mcp.refused("whoami", {name: 1, "resaon": 1})

    assert f"<a name of {len(name)} characters>" in said
    call = (await db.scalars(select(MCPToolCall))).one()
    assert "hunter2" not in f"{said} {call.error_message} {call.arguments}"
    assert "resaon" in call.arguments
