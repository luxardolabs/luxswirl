"""A saved check is run at once, enabled or not, on the agent that runs it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_run_model import CheckRun
from app.models.enum_model import CheckRunStatus
from app.services.core.agent_core_service import AgentCoreService
from fixtures.check_runs import (
    CHECKS,
    FAILED,
    add_agent,
    answer,
    api,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.factories import make_check
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


async def _check(db: AsyncSession, agent: Agent, **fields: Any) -> UUID:
    check = make_check(
        agent_id=agent.id,
        **{"check_type": "tcp", "target": "db.example.com:5432", **fields},
    )
    db.add(check)
    await db.flush()
    return check.id


async def _run(
    client: AsyncClient, check_id: UUID, who: dict[str, str], **body: Any
) -> Response:
    return await client.post(f"{CHECKS}/{check_id}/run", json=body, headers=who)


@pytest.mark.parametrize("enabled", [True, False])
async def test_only_an_enabled_checks_run_is_its_own(
    db: AsyncSession, client: AsyncClient, enabled: bool
) -> None:
    agent = await add_agent(db)
    check_id = await _check(db, agent, enabled=enabled, retry_attempts=3)
    editor = await token_of(db, "editor")

    asked = await _run(client, check_id, editor)
    assert asked.status_code == 202, asked.text
    assert api_body(asked)["stored"] is enabled

    (order,) = await orders(client, agent.id)
    assert order["report"] is enabled
    # Run because someone asked, so never skipped as a disabled one.
    assert order["check"]["enabled"] is True
    assert (order["check"]["id"], order["check"]["retry_attempts"]) == (
        str(check_id),
        3,
    )

    run_id = api_body(asked)["id"]
    await answer(client, run_id, FAILED, will_retry=enabled)
    ended = api_body(await client.get(f"{CHECKS}/runs/{run_id}", headers=editor))
    assert (ended["check_id"], ended["will_retry"]) == (str(check_id), enabled)


async def test_one_disabled_before_the_agent_takes_it_is_not_reported(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    check_id = await _check(db, agent)
    await _run(client, check_id, await token_of(db, "editor"))
    await db.execute(update(Check).where(Check.id == check_id).values(enabled=False))
    (order,) = await orders(client, agent.id)
    assert order["report"] is False


async def test_a_check_several_agents_run_asks_which(
    db: AsyncSession, client: AsyncClient
) -> None:
    one, two = await add_agent(db, tags=["edge"]), await add_agent(db, tags=["edge"])
    stranger = await add_agent(db)
    check_id = await _check(
        db, one, assignment_mode="replicate", agent_selector={"tags": ["edge"]}
    )
    editor = await token_of(db, "editor")

    assert (await _run(client, check_id, editor)).status_code == 422
    assert (
        await _run(client, check_id, editor, agent_id=str(stranger.id))
    ).status_code == 422
    named = await _run(client, check_id, editor, agent_id=str(two.id))
    assert api_body(named)["agent_id"] == str(two.id)
    assert await orders(client, one.id) == []
    assert len(await orders(client, two.id)) == 1


async def test_no_such_check_and_a_heartbeat_are_not_found(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    beat = await _check(db, agent, check_type="heartbeat", target="heartbeat")
    for check_id in (uuid4(), beat):
        assert (await _run(client, check_id, editor)).status_code == 404


async def test_holding_the_agent_out_fails_its_runs(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    run_id = api_body(await _run(client, await _check(db, agent), editor))["id"]
    await AgentCoreService.pause_agent(db, agent.id)

    ended = api_body(await client.get(f"{CHECKS}/runs/{run_id}", headers=editor))
    assert ended["status"] == "failed" and "held out" in ended["error"]
    run = await db.scalar(select(CheckRun).execution_options(populate_existing=True))
    assert run is not None
    assert (run.status, run.body) == (CheckRunStatus.FAILED, None)
