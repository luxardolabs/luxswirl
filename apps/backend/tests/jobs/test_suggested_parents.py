"""Suggested parents: a machine's ping check for the other checks on it, the dependents
whose parent pings another machine, and a suggestion applied by the dependents call."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _agent(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _check(
    db: AsyncSession,
    agent_id: UUID,
    name: str,
    check_type: str,
    target: str,
    **more: Any,
) -> UUID:
    check = make_check(
        agent_id=agent_id,
        display_name=name,
        check_type=check_type,
        target=target,
        **more,
    )
    db.add(check)
    await db.flush()
    return check.id


async def _ask(db: AsyncSession, **arguments: Any) -> dict[str, Any]:
    _, token = await make_mcp_token(db, "viewer", ["checks:read", "jobs:read"])
    async with mcp_client(token) as mcp:
        told: dict[str, Any] = await mcp.call("suggest_check_parents", arguments)
    return told


async def test_a_service_goes_under_the_ping_of_its_machine(db: AsyncSession) -> None:
    agent, other = await _agent(db), await _agent(db)
    ping = await _check(db, agent, "ping", "ping", "10.0.0.1")
    kept = await _check(
        db, agent, "kept", "tcp", "10.0.0.1:22", depends_on_check_id=ping
    )
    web = await _check(db, agent, "web", "http", "http://10.0.0.1:8080")
    script = await _check(db, agent, "script", "synthetic", "http://10.0.0.1")
    await _check(db, agent, "elsewhere", "tcp", "10.0.0.2:22")
    await _check(db, agent, "off", "tcp", "10.0.0.1:23", enabled=False)
    await _check(db, other, "their site", "tcp", "10.0.0.1:22")

    told = await _ask(db)
    (suggestion,) = told["suggestions"]
    assert (suggestion["parent_id"], suggestion["host"]) == (str(ping), "10.0.0.1")
    assert {(a["name"], a["needs_admin"]) for a in suggestion["add"]} == {
        ("web", False),
        ("script", True),
    }
    assert set(suggestion["dependent_ids"]) == {str(kept), str(web), str(script)}
    assert told["parent_elsewhere"] == told["parent_unsure"] == []
    assert await _ask(db, agent_id=str(other)) == {**told, "suggestions": []}


async def test_a_suggestion_is_applied_by_the_dependents_call(db: AsyncSession) -> None:
    agent = await _agent(db)
    ping = await _check(db, agent, "ping", "ping", "10.0.0.1")
    web = await _check(db, agent, "web", "http", "http://10.0.0.1")
    (suggestion,) = (await _ask(db))["suggestions"]

    _, token = await make_mcp_token(db, "editor", ["checks:write"])
    async with mcp_client(token) as mcp:
        assert await mcp.call(
            "set_check_dependents",
            {
                "check_id": suggestion["parent_id"],
                "dependent_ids": suggestion["dependent_ids"],
            },
        ) == {"added": 1, "removed": 0}
    db.expire_all()
    check = await db.get(Check, web)
    assert check is not None
    assert check.depends_on_check_id == ping
    assert (await _ask(db))["suggestions"] == []


async def test_a_name_and_an_address_are_one_machine_when_a_scan_says_so(
    db: AsyncSession,
) -> None:
    agent = await _agent(db)
    await _check(db, agent, "ping", "ping", "10.0.0.1")
    await _check(db, agent, "web", "http", "https://nas.lan")
    assert (await _ask(db))["suggestions"] == []

    db.add(
        Job(
            job_type=JobType.NETWORK_SCAN,
            agent_id=agent,
            status=JobStatus.COMPLETED,
            params={},
            result={"discovered_hosts": [{"ip": "10.0.0.1", "hostname": "nas.lan"}]},
        )
    )
    await db.flush()
    (suggestion,) = (await _ask(db))["suggestions"]
    assert [(a["name"], a["matched_by"]) for a in suggestion["add"]] == [
        ("web", "scan")
    ]


async def test_a_dependent_whose_host_moved_is_told_of(db: AsyncSession) -> None:
    agent = await _agent(db)
    old = await _check(db, agent, "ping old", "ping", "10.0.0.1")
    new = await _check(db, agent, "ping new", "ping", "10.0.0.2")
    await _check(db, agent, "web", "http", "http://10.0.0.2", depends_on_check_id=old)
    await _check(db, agent, "named", "http", "http://app.lan", depends_on_check_id=old)
    # A machine behind another is what a chain is for.
    await _check(db, agent, "ping vm", "ping", "10.0.0.3", depends_on_check_id=old)

    told = await _ask(db)
    (moved,) = told["parent_elsewhere"]
    assert (moved["name"], moved["host"], moved["parent_host"]) == (
        "web",
        "10.0.0.2",
        "10.0.0.1",
    )
    assert (moved["own_ping_id"], moved["own_ping_name"]) == (str(new), "ping new")
    assert [each["name"] for each in told["parent_unsure"]] == ["named"]


async def test_a_link_that_would_loop_is_not_suggested(db: AsyncSession) -> None:
    agent = await _agent(db)
    web = await _check(db, agent, "web", "http", "http://10.0.0.1")
    await _check(db, agent, "ping", "ping", "10.0.0.1", depends_on_check_id=web)

    told = await _ask(db)
    assert told["suggestions"] == []
    assert [each["name"] for each in told["not_possible"]] == ["web"]


async def test_a_check_placed_by_a_selector_is_left_out(db: AsyncSession) -> None:
    agent = await _agent(db)
    placed = {"assignment_mode": "replicate", "agent_selector": {"tags": ["x"]}}
    await _check(db, agent, "ping", "ping", "10.0.0.1", **placed)
    await _check(db, agent, "web", "http", "http://10.0.0.1")
    assert (await _ask(db))["suggestions"] == []
