"""The one-series-per-agent rule judges a write that changes where a check runs
or what series it writes, never one that leaves them as they are.

A pair that already shares a series (made before the rule, or after an agent
joined a selector's pool, which the rule does not judge) can still be edited
through the web form (which sends every field), an import overwrite, and a bulk
move of its placed half (which runs where its selector says, whoever owns it).
"""

from __future__ import annotations

from uuid import UUID

import pytest
from app.core.exceptions import CheckSharesSeriesException
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TAGS = {"tags": ["adv:prod"]}
TARGET = "https://api.adv.test/health"


async def _pair(db: AsyncSession, suffix: str) -> tuple[UUID, UUID, UUID, UUID]:
    """A legacy pair: a replicate 'web' on `owner` matching `runner`, and
    `runner`'s own manual 'web' of the same type and target."""
    owner = make_agent(agent_name=f"adv-owner-{suffix}", tags=[])
    runner = make_agent(agent_name=f"adv-runner-{suffix}", tags=["adv:prod"])
    spare = make_agent(agent_name=f"adv-spare-{suffix}", tags=[])
    db.add_all([owner, runner, spare])
    await db.flush()
    placed = make_check(
        agent_id=owner.id,
        display_name="web",
        check_type="http",
        target=TARGET,
        assignment_mode="replicate",
        agent_selector=TAGS,
    )
    manual = make_check(
        agent_id=runner.id, display_name="web", check_type="http", target=TARGET
    )
    db.add_all([placed, manual])
    await db.flush()
    return placed.id, manual.id, spare.id, owner.id


async def test_an_edit_that_leaves_the_series_fields_as_they_are_is_made(
    db: AsyncSession,
) -> None:
    _, manual, _, _ = await _pair(db, "web")
    # Control: an edit naming no series field is made.
    kept = await CheckCoreService.update_check(
        db, manual, CheckUpdate(interval_seconds=120)
    )
    assert kept.interval_seconds == 120
    # The web edit form always sends target and assignment_mode (unchanged):
    # only the description changes, yet the edit is refused.
    try:
        await CheckCoreService.update_check(
            db,
            manual,
            CheckUpdate(
                target=TARGET, assignment_mode="manual", description="on-call note"
            ),
        )
        refused = None
    except CheckSharesSeriesException as e:
        refused = e
    assert refused is None, f"unchanged series fields refused: {refused}"


async def test_a_bulk_move_of_a_placed_check_is_made_as_it_runs_where_it_did(
    db: AsyncSession,
) -> None:
    placed, _, spare, owner = await _pair(db, "move")
    lone = make_check(
        agent_id=owner,
        display_name="api",
        check_type="http",
        target=TARGET,
        assignment_mode="replicate",
        agent_selector=TAGS,
    )
    db.add(lone)
    await db.flush()
    # A replicate check runs on its selector's agents whatever agent owns it:
    # the move changes no series, yet it is refused.
    outcome = await CheckCoreService.bulk_modify(
        db, [lone.id, placed], CheckUpdate(), new_agent_id=spare, actor_is_admin=False
    )
    # Control: the placed check with no namesake moves.
    assert lone.agent_id == spare
    assert outcome["failure_count"] == 0, outcome["errors"]
