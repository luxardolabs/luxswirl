"""Agents over MCP: named, approved, held, keyed and deleted, under the admin
API's own rules, the synthetic-check ones included.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

import pytest
from app.background.maintenance_handlers import agent_delete
from app.models.agent_model import Agent
from app.models.maintenance_job_model import MaintenanceJob
from app.models.mcp_tool_call_model import MCPToolCall
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LIFECYCLE = {
    "update_agent",
    "approve_agent",
    "reject_agent",
    "pause_agent",
    "resume_agent",
    "disable_agent",
    "enable_agent",
    "archive_agent",
    "restore_agent",
    "force_reload_agent",
    "revoke_agent_key",
}
KEYS = {"create_agent_key", "regenerate_agent_key"}
WRITES = LIFECYCLE | KEYS | {"delete_agent"}

# An admin's "Read and write" token: an admin, without `checks:admin`.
READ_WRITE = ["*:read", "*:write"]


async def _token(db: AsyncSession, role: str, scopes: list[str]) -> str:
    return (await make_mcp_token(db, role, scopes))[1]


async def _agent(db: AsyncSession, **overrides: Any) -> UUID:
    agent = make_agent(**overrides)
    db.add(agent)
    await db.flush()
    return agent.id


async def _stored(db: AsyncSession, agent_id: UUID) -> Agent | None:
    db.expire_all()
    return await db.get(Agent, agent_id)


async def _synthetic_for_tag(db: AsyncSession, tag: str) -> None:
    """A synthetic check that runs on every agent with `tag`."""
    db.add(
        make_check(
            agent_id=await _agent(db, tags=[tag]),
            check_type="synthetic",
            target="https://app.test",
            script_code="x = 1",
            assignment_mode="replicate",
            agent_selector={"tags": [tag]},
        )
    )
    await db.flush()


async def test_an_agent_is_named_and_tagged(db: AsyncSession) -> None:
    agent_id = await _agent(db, agent_name=None, tags=None)
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        named = await mcp.call(
            "update_agent",
            {
                "agent_id": str(agent_id),
                "changes": {
                    "agent_name": "rack-1",
                    "tags": ["lab"],
                    "heartbeat_interval": 30,
                },
            },
        )
        reported = await mcp.refused(
            "update_agent",
            {"agent_id": str(agent_id), "changes": {"version": "9.9.9"}},
        )

    assert (named["agent_name"], named["tags"]) == ("rack-1", ["lab"])
    assert "reported by the agent" in reported
    stored = await _stored(db, agent_id)
    assert stored is not None
    assert (stored.agent_name, stored.heartbeat_interval) == ("rack-1", 30)


async def test_an_agent_walks_its_lifecycle(db: AsyncSession) -> None:
    agent_id = await _agent(db, approval_status="pending")
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        for tool, reason, expected in (
            ("reject_agent", "unknown host", "rejected"),
            ("approve_agent", None, "active"),
            ("pause_agent", "maintenance", "paused"),
            ("resume_agent", None, "active"),
            ("disable_agent", "moving racks", "disabled"),
            ("enable_agent", None, "active"),
            ("archive_agent", None, "archived"),
            ("restore_agent", None, "disabled"),
        ):
            arguments = {"agent_id": str(agent_id)}
            if reason:
                arguments["reason"] = reason
            after = await mcp.call(tool, arguments)
            assert after["approval_status"] == expected, tool
            if reason:
                assert after["status_reason"] == reason, tool
            assert "luxswirl_ak_" not in json.dumps(after), tool
        wrong_state = await mcp.refused("resume_agent", {"agent_id": str(agent_id)})

    assert "disabled" in wrong_state


async def test_a_forced_reload_marks_the_agent_s_checks_changed(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db, checks_updated_at=None)
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        await mcp.call("force_reload_agent", {"agent_id": str(agent_id)})

    stored = await _stored(db, agent_id)
    assert stored is not None and stored.checks_updated_at is not None


# ── A synthetic check runs code on the agents it reaches ────────────────────


@pytest.mark.parametrize(
    ("role", "scopes", "allowed"),
    [
        ("editor", ["*"], False),
        ("admin", READ_WRITE, False),
        ("admin", ["*"], True),
    ],
    ids=["editor", "admin-read-write", "admin-full"],
)
async def test_only_an_admin_brings_an_agent_into_a_synthetic_check_s_reach(
    db: AsyncSession, role: str, scopes: list[str], allowed: bool
) -> None:
    await _synthetic_for_tag(db, "browser")
    retagged = await _agent(db, tags=["db"])
    pending = await _agent(db, tags=["browser"], approval_status="pending")
    owner = await _agent(db)
    db.add(
        make_check(
            agent_id=owner,
            check_type="synthetic",
            target="https://app.test",
            script_code="x = 1",
        )
    )
    await db.flush()
    calls = [
        ("update_agent", {"agent_id": str(retagged), "changes": {"tags": ["browser"]}}),
        ("approve_agent", {"agent_id": str(pending)}),
        ("delete_agent", {"agent_id": str(owner)}),
    ]

    async with mcp_client(await _token(db, role, scopes)) as mcp:
        for tool, arguments in calls:
            if allowed:
                await mcp.call(tool, arguments)
            else:
                assert "admin" in await mcp.refused(tool, arguments), tool

    after = await _stored(db, retagged)
    assert after is not None and after.tags == (["browser"] if allowed else ["db"])
    after = await _stored(db, pending)
    assert after is not None
    assert after.approval_status == ("active" if allowed else "pending")
    jobs = await db.scalar(select(func.count()).select_from(MaintenanceJob))
    assert jobs == (1 if allowed else 0)


# ── Delete ──────────────────────────────────────────────────────────────────


async def test_a_delete_queues_the_job_that_removes_the_agent(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db)
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        queued = await mcp.call("delete_agent", {"agent_id": str(agent_id)})
        job = await mcp.call("get_maintenance_job", {"job_id": queued["id"]})

    assert (job["kind"], job["target_id"]) == ("agent_delete", str(agent_id))
    row = await db.get(MaintenanceJob, UUID(queued["id"]))
    assert row is not None
    await agent_delete.handle(db, row)
    assert await _stored(db, agent_id) is None


# ── Keys ────────────────────────────────────────────────────────────────────


async def test_a_key_is_in_its_answer_alone(
    db: AsyncSession, app_logs: list[logging.LogRecord]
) -> None:
    agent_id = await _agent(db)
    arguments = {"agent_id": str(agent_id)}
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        first = await mcp.call("create_agent_key", arguments)
        again = await mcp.refused("create_agent_key", arguments)
        rotated = await mcp.call("regenerate_agent_key", arguments)
        read = await mcp.call("get_agent", arguments)

    keys = [first["api_key"], rotated["api_key"]]
    assert all(key.startswith("luxswirl_ak_") for key in keys)
    assert keys[0] != keys[1]
    assert first["agent_id"] == rotated["agent_id"] == str(agent_id)
    assert "already has an API key" in again
    db.expire_all()
    audited = (
        await db.scalars(
            select(MCPToolCall).where(
                MCPToolCall.tool_name.in_(["create_agent_key", "regenerate_agent_key"])
            )
        )
    ).all()
    assert len(audited) == 3
    kept = [
        json.dumps(read),
        *(
            repr({c.key: getattr(row, c.key) for c in row.__table__.columns})
            for row in audited
        ),
        *(repr(vars(record)) + record.getMessage() for record in app_logs),
    ]
    assert app_logs, "the calls log, so the search below has something to read"
    for key in keys:
        assert [text for text in kept if key in text] == []


async def test_a_revoke_ends_the_install_s_access(db: AsyncSession) -> None:
    agent_id = await _agent(db, api_key_hash="h", recovery_secret_hash="s")
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        done = await mcp.call("revoke_agent_key", {"agent_id": str(agent_id)})

    assert done == {"agent_id": str(agent_id), "revoked": True}
    stored = await _stored(db, agent_id)
    assert stored is not None
    assert (stored.api_key_hash, stored.recovery_secret_hash) == (None, None)


# ── Who may call them ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("role", "scopes", "expected"),
    [
        ("viewer", ["*"], set()),
        ("editor", ["*:read"], set()),
        ("editor", ["agents:write"], LIFECYCLE),
        ("editor", ["agents:write", "checks:write"], LIFECYCLE | {"delete_agent"}),
        # Issuing a key needs an admin's scopes on both families.
        ("editor", ["agents:*"], LIFECYCLE),
        ("editor", ["agents:*", "checks:admin"], LIFECYCLE | KEYS),
        ("editor", ["agents:admin", "checks:admin"], set()),
        ("editor", ["*"], WRITES),
    ],
)
async def test_who_may_call_the_agent_tools(
    db: AsyncSession, role: str, scopes: list[str], expected: set[str]
) -> None:
    async with mcp_client(await _token(db, role, scopes)) as mcp:
        assert set(await mcp.tools()) & WRITES == expected


async def test_what_ends_an_agent_s_access_is_marked_destructive(
    db: AsyncSession,
) -> None:
    async with mcp_client(await _token(db, "editor", ["*"])) as mcp:
        tools = await mcp.tools()

    marked = {
        name
        for name in WRITES
        if (tools[name].get("annotations") or {}).get("destructiveHint")
    }
    assert marked == {
        "delete_agent",
        "reject_agent",
        "regenerate_agent_key",
        "revoke_agent_key",
    }
