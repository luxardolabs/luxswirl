"""How often a check retries when nobody said: a new check takes the setting, a
stored null runs none and is exported and copied as none."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.check_model import Check
from app.schemas.check_schema import BulkCheckCreateRequest, CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _agent(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _retries(db: AsyncSession, agent_id: UUID) -> list[int | None]:
    return list(
        await db.scalars(select(Check.retry_attempts).where(Check.agent_id == agent_id))
    )


async def _made(db: AsyncSession, how: str, **named: Any) -> list[int | None]:
    agent_id = await _agent(db)
    if how == "one":
        data = CheckCreate.model_validate(
            {"display_name": "c", "check_type": "ping", "target": "127.0.0.1", **named}
        )
        await CheckCoreService.create_check(db, agent_id, data)
    else:
        request = BulkCheckCreateRequest.model_validate(
            {"url": "ping://127.0.0.1", **named}
        )
        await CheckCoreService.bulk_create_checks(db, agent_id, [request])
    return await _retries(db, agent_id)


@pytest.mark.parametrize("how", ["one", "bulk"])
async def test_a_create_that_leaves_them_out_takes_the_setting(
    db: AsyncSession, how: str
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    assert await _made(db, how) == [2]
    await SettingsCoreService.set_setting(db, "check.default_retry_attempts", 4)
    assert await _made(db, how) == [4]


@pytest.mark.parametrize("how", ["one", "bulk"])
async def test_a_zero_stays_a_zero(db: AsyncSession, how: str) -> None:
    assert await _made(db, how, retry_attempts=0) == [0]


@pytest.mark.parametrize(("stored", "runs"), [(3, 3), (0, 0), (None, 0)])
async def test_an_export_and_a_clone_retry_as_the_check_does(
    db: AsyncSession, stored: int | None, runs: int
) -> None:
    agent_id, other_id = await _agent(db), await _agent(db)
    check = make_check(agent_id=agent_id, retry_attempts=stored)
    db.add(check)
    await db.flush()
    # The column's own default stands in for a None at insert.
    check.retry_attempts = stored
    await db.flush()
    (entry,) = (await CheckTransferCoreService.export_document(db, agent_id)).checks
    assert entry.retry_attempts == runs
    clone = await CheckCoreService.clone_check(db, check.id, other_id)
    assert clone.retry_attempts == runs


async def test_a_clone_told_to_clear_them_retries_none(db: AsyncSession) -> None:
    agent_id, other_id = await _agent(db), await _agent(db)
    check = make_check(agent_id=agent_id, retry_attempts=3)
    db.add(check)
    await db.flush()
    clone = await CheckCoreService.clone_check(
        db, check.id, other_id, CheckUpdate(retry_attempts=None)
    )
    assert clone.retry_attempts == 0
