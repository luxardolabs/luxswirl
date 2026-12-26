"""A caller waits for its run with no database connection held, and is answered as soon
as the agent is; so is an agent that asks before anyone has."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.check_run_core_service import WAITS_FOR_USER
from fixtures.check_runs import (
    CHECKS,
    PASSED,
    add_agent,
    answer,
    api,
    claim,
    http_body,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

MARK = "canary-in-the-call"


async def _an_agent_answers(agent_id: Any) -> None:
    async with api() as client:
        (order,) = api_body(await claim(client, agent_id, wait=10))["runs"]
        await answer(client, order["run_id"], PASSED)


async def test_the_tool_answers_with_the_result(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_db() as db:
        agent = await add_agent(db)
        agent_id = agent.id
        _, token = await make_mcp_token(db, "editor", ["*"])
        await db.commit()

    async with mcp_client(token) as mcp:
        began = time.monotonic()
        run, _ = await asyncio.gather(
            mcp.call(
                "test_check",
                http_body(
                    agent_id,
                    check_type="postgres",
                    connection_string=f"postgresql://u:{MARK}@db.example.com/x",
                    wait_seconds=20,
                ),
            ),
            _an_agent_answers(agent_id),
        )
        took = time.monotonic() - began
        again = await mcp.call("get_check_run", {"run_id": run["id"]})
    assert (run["status"], run["result"]["success"]) == ("finished", True)
    assert again == run
    assert took < 8

    async with worker_db() as db:
        calls = (await db.scalars(select(MCPToolCall))).all()
    kept = json.dumps([call.arguments for call in calls])
    assert "db.example.com" in kept and MARK not in kept


async def test_a_run_still_open_is_answered_as_it_is(db: AsyncSession) -> None:
    agent = await add_agent(db)
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        run = await mcp.call("test_check", http_body(agent.id, wait_seconds=1))
        assert "wait_seconds" in await mcp.refused(
            "test_check", http_body(agent.id, wait_seconds=600)
        )
    assert run["status"] == "waiting" and run["message"]


async def test_the_api_waits_too(db: AsyncSession) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    async with api() as client:
        run = api_body(
            await client.post(
                f"{CHECKS}/test", json=http_body(agent.id), headers=editor
            )
        )
        began = time.monotonic()
        url = f"{CHECKS}/runs/{run['id']}"
        still = await client.get(url, params={"wait": 1}, headers=editor)
        assert api_body(still)["status"] == "waiting"
        assert time.monotonic() - began >= 1
        past = await client.get(url, params={"wait": 60}, headers=editor)
        assert past.status_code == 422


async def test_only_so_many_of_a_user_are_held_open(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    """One past it is answered at once, as the run is: never a refusal."""
    async with worker_db() as db:
        agent = await add_agent(db)
        body = http_body(agent.id)
        editor, other = await token_of(db, "editor"), await token_of(db, "admin")
        await db.commit()
    async with api() as client:
        asked = await client.post(f"{CHECKS}/test", json=body, headers=editor)
        url = f"{CHECKS}/runs/{api_body(asked)['id']}"

        async def held(who: dict[str, str]) -> bool:
            began = time.monotonic()
            got = await client.get(url, params={"wait": 3}, headers=who)
            assert api_body(got)["status"] == "waiting"
            return time.monotonic() - began >= 3

        many = await asyncio.gather(
            *(held(editor) for _ in range(WAITS_FOR_USER + 5)), held(other)
        )
        assert sum(many[:-1]) == WAITS_FOR_USER
        assert many[-1] is True
        # They end, and leave room again.
        assert await held(editor) is True
