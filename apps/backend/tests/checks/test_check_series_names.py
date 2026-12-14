"""A check never runs on an agent beside another check of its name, type and
target host, either of the two placed by selector: the two would write one
metrics series. Judged on create, edit and move; an agent that joins a
selector's pool later is not judged.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from app.core.exceptions import CheckNameTakenException, CheckSharesSeriesException
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TAGS = {"tags": ["series:prod"]}


async def _agent(db: AsyncSession, name: str, tags: list[str] | None = None) -> UUID:
    agent = make_agent(agent_name=name, tags=tags or [])
    db.add(agent)
    await db.flush()
    return agent.id


async def _check(db: AsyncSession, agent_id: UUID, **fields) -> UUID:
    check = make_check(agent_id=agent_id, **fields)
    db.add(check)
    await db.flush()
    return check.id


def _web(mode: str = "manual", selector=None, target="https://api.series.test/health"):
    return CheckCreate(
        display_name="web",
        check_type="http",
        target=target,
        assignment_mode=mode,
        agent_selector=selector,
    )


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_a_placed_check_is_refused_beside_an_agents_own_namesake(
    db: AsyncSession, mode: str
) -> None:
    owner = await _agent(db, "series-owner")
    runner = await _agent(db, "series-runner", ["series:prod"])
    await _check(
        db,
        runner,
        display_name="web",
        check_type="http",
        target="https://api.series.test/other-path",
    )
    with pytest.raises(CheckSharesSeriesException) as refused:
        await CheckCoreService.create_check(db, owner, _web(mode, TAGS))
    assert refused.value.status_code == 409
    assert "Agent 'series-runner' already runs a check named 'web'" in str(
        refused.value
    )
    assert isinstance(refused.value, CheckNameTakenException)


async def test_a_placed_check_of_another_target_or_off_the_pool_is_made(
    db: AsyncSession,
) -> None:
    owner = await _agent(db, "series-owner-ok")
    runner = await _agent(db, "series-runner-ok", ["series:prod"])
    elsewhere = await _agent(db, "series-elsewhere", ["series:dev"])
    await _check(
        db, runner, display_name="web", check_type="http", target="https://other.test"
    )
    await _check(
        db,
        elsewhere,
        display_name="web",
        check_type="http",
        target="https://api.series.test/health",
    )
    made = await CheckCoreService.create_check(db, owner, _web("replicate", TAGS))
    assert made.assignment_mode == "replicate"


async def test_an_agents_own_check_is_refused_where_a_placed_namesake_runs(
    db: AsyncSession,
) -> None:
    owner = await _agent(db, "series-placer")
    runner = await _agent(db, "series-host", ["series:prod"])
    await _check(
        db,
        owner,
        display_name="web",
        check_type="http",
        target="https://api.series.test/health",
        assignment_mode="replicate",
        agent_selector=TAGS,
    )
    with pytest.raises(CheckSharesSeriesException):
        await CheckCoreService.create_check(db, runner, _web())


async def test_an_edit_that_brings_a_placed_check_onto_a_namesake_is_refused(
    db: AsyncSession,
) -> None:
    owner = await _agent(db, "series-editor-owner")
    runner = await _agent(db, "series-editor-runner", ["series:prod"])
    await _check(
        db,
        runner,
        display_name="web",
        check_type="http",
        target="https://api.series.test/health",
    )
    placed = await _check(
        db,
        owner,
        display_name="web",
        check_type="http",
        target="https://api.series.test/health",
        assignment_mode="replicate",
        agent_selector={"tags": ["series:none"]},
    )
    with pytest.raises(CheckSharesSeriesException):
        await CheckCoreService.update_check(
            db, placed, CheckUpdate(agent_selector=TAGS)
        )
    # An edit of a field that moves nothing is not judged again.
    kept = await CheckCoreService.update_check(
        db, placed, CheckUpdate(interval_seconds=90)
    )
    assert kept.interval_seconds == 90


async def test_a_bulk_move_onto_an_agent_a_placed_namesake_runs_on_is_refused(
    db: AsyncSession,
) -> None:
    placer = await _agent(db, "series-move-placer")
    source = await _agent(db, "series-move-source")
    target = await _agent(db, "series-move-target", ["series:prod"])
    await _check(
        db,
        placer,
        display_name="web",
        check_type="http",
        target="https://api.series.test/health",
        assignment_mode="replicate",
        agent_selector=TAGS,
    )
    moving = await _check(
        db,
        source,
        display_name="web",
        check_type="http",
        target="https://api.series.test/health",
    )
    outcome = await CheckCoreService.bulk_modify(
        db, [moving], CheckUpdate(), new_agent_id=target, actor_is_admin=False
    )
    assert (outcome["success_count"], outcome["failure_count"]) == (0, 1)
    assert "already runs a check named 'web'" in outcome["errors"][0]
    stays = (
        await db.execute(select(Check.agent_id).where(Check.id == moving))
    ).scalar()
    assert stays == source
