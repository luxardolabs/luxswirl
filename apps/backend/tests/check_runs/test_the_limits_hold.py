"""The limits, against one user alone and against requests that arrive together."""

from __future__ import annotations

import asyncio

import pytest
from app.models.check_run_model import CheckRun
from app.services.core.check_run_core_service import (
    MAX_OPEN_FOR_USER,
    MAX_OPEN_RUNS,
)
from fixtures.check_runs import CHECKS, add_agent, api, http_body, token_of
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration
TARGET = "https://93.184.216.34/"


@pytest.mark.parametrize("together", [False, True], ids=["control", "together"])
async def test_no_more_are_open_than_the_limit(
    worker_db: async_sessionmaker[AsyncSession], together: bool
) -> None:
    async with worker_db() as db:
        agent = await add_agent(db)
        body = http_body(agent.id, target=TARGET)
        who = await token_of(db, "editor")
        await db.commit()
    async with api() as client:

        async def ask() -> int:
            got = await client.post(f"{CHECKS}/test", json=body, headers=who)
            return got.status_code

        if together:
            codes = await asyncio.gather(*(ask() for _ in range(12)))
        else:
            codes = [await ask() for _ in range(12)]
    async with worker_db() as db:
        count = await db.scalar(select(func.count()).select_from(CheckRun))
    assert count == codes.count(202) == MAX_OPEN_FOR_USER


async def test_one_user_leaves_room_for_another_until_the_agent_is_full(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db)
    body = http_body(agent.id, target=TARGET)
    codes = []
    async with api() as client:
        for _ in range(MAX_OPEN_RUNS // MAX_OPEN_FOR_USER + 1):
            who = await token_of(db, "editor")
            for _ in range(MAX_OPEN_FOR_USER):
                got = await client.post(f"{CHECKS}/test", json=body, headers=who)
                codes.append(got.status_code)
    assert codes == [202] * MAX_OPEN_RUNS + [429] * MAX_OPEN_FOR_USER
