"""The one-series-per-agent rule judges an edit by its effect: a value that
differs from the stored one but places the check exactly as before (a selector
with its default match mode spelled out, its tags in another order, a manual
check's leftover selector cleared) is no change, so a pair that already shares
a series (made before the rule, or after an agent joined a selector's pool) is
still edited and imported over."""

from __future__ import annotations

from uuid import UUID

import pytest
from app.core.exceptions import CheckSharesSeriesException
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TARGET = "https://api.adv2.test/health"


async def _agents(db: AsyncSession, suffix: str, tags: list[str]) -> tuple[UUID, UUID]:
    owner = make_agent(agent_name=f"adv2-owner-{suffix}", tags=[])
    runner = make_agent(agent_name=f"adv2-runner-{suffix}", tags=tags)
    db.add_all([owner, runner])
    await db.flush()
    return owner.id, runner.id


async def _add(db: AsyncSession, agent_id: UUID, **fields) -> UUID:
    fields.setdefault("target", TARGET)
    check = make_check(
        agent_id=agent_id, display_name="web", check_type="http", **fields
    )
    db.add(check)
    await db.flush()
    return check.id


async def _refused(db: AsyncSession, check_id: UUID, data: CheckUpdate) -> str | None:
    try:
        async with db.begin_nested():
            await CheckCoreService.update_check(db, check_id, data)
    except CheckSharesSeriesException as e:
        return str(e)
    return None


async def test_a_selector_sent_with_its_default_match_mode_is_not_a_change(
    db: AsyncSession,
) -> None:
    owner, runner = await _agents(db, "mode", ["adv2:prod"])
    # A legacy pair: a replicate 'web' stored as the admin API / import store it
    # (no match_mode, so "all"), and the runner's own 'web'.
    placed = await _add(
        db, owner, assignment_mode="replicate", agent_selector={"tags": ["adv2:prod"]}
    )
    await _add(db, runner)
    # Control: the selector sent exactly as stored is not judged.
    assert (
        await _refused(db, placed, CheckUpdate(agent_selector={"tags": ["adv2:prod"]}))
        is None
    )
    # The same selector with its default match_mode spelled out (what the web
    # form's selector writes) places the check on exactly the same agents.
    refused = await _refused(
        db,
        placed,
        CheckUpdate(
            agent_selector={"tags": ["adv2:prod"], "match_mode": "all"},
            description="note",
        ),
    )
    assert refused is None, f"an unchanged placement refused: {refused}"


async def test_a_selector_with_its_tags_reordered_is_not_a_change(
    db: AsyncSession,
) -> None:
    owner, runner = await _agents(db, "order", ["adv2:prod", "adv2:eu"])
    placed = await _add(
        db,
        owner,
        assignment_mode="replicate",
        agent_selector={"tags": ["adv2:prod", "adv2:eu"], "match_mode": "all"},
    )
    await _add(db, runner)
    # Control: same order.
    assert (
        await _refused(
            db,
            placed,
            CheckUpdate(
                agent_selector={"tags": ["adv2:prod", "adv2:eu"], "match_mode": "all"}
            ),
        )
        is None
    )
    # A tag set is a set: reordered, it matches the same agents.
    refused = await _refused(
        db,
        placed,
        CheckUpdate(
            agent_selector={"tags": ["adv2:eu", "adv2:prod"], "match_mode": "all"}
        ),
    )
    assert refused is None, f"an unchanged placement refused: {refused}"


async def test_an_import_overwrite_of_a_manual_check_with_a_leftover_selector_is_made(
    db: AsyncSession,
) -> None:
    owner, runner = await _agents(db, "leftover", ["adv2:prod"])
    # The runner's 'web' was replicate once and was switched to manual by an
    # edit, which keeps the old selector on the row.
    own = await _add(
        db,
        runner,
        assignment_mode="replicate",
        agent_selector={"tags": ["adv2:nobody"]},
    )
    switched = await CheckCoreService.update_check(
        db, own, CheckUpdate(assignment_mode="manual")
    )
    assert switched.agent_selector == {"tags": ["adv2:nobody"]}
    # Later a placed namesake reaches the runner (the pair the rule allows to
    # exist: an agent joined the selector's pool).
    await _add(
        db, owner, assignment_mode="replicate", agent_selector={"tags": ["adv2:prod"]}
    )
    entry = {"name": "web", "check_type": "http", "target": TARGET}
    # Control: an overwrite that names no placement is made.
    done = await CheckTransferCoreService.bulk_import_checks(
        db, runner, [{**entry, "description": "a"}], True, actor_is_admin=True
    )
    assert done["updated"] == 1, done
    # A placement is whole: an entry naming its manual mode sends no selector,
    # which differs from the leftover one. A manual check runs on its own agent
    # whatever selector it holds, so nothing about where it runs changes.
    result = await CheckTransferCoreService.bulk_import_checks(
        db,
        runner,
        [{**entry, "assignment_mode": "manual", "description": "b"}],
        True,
        actor_is_admin=True,
    )
    assert result["errors"] == [], result
    assert result["updated"] == 1, result


async def test_a_refused_overwrite_then_a_child_naming_it_as_parent(
    db: AsyncSession,
) -> None:
    owner, runner = await _agents(db, "link", ["adv2:prod"])
    await _add(
        db,
        owner,
        assignment_mode="replicate",
        agent_selector={"tags": ["adv2:prod"]},
        target="https://other.adv2.test/",
    )
    own = await _add(db, runner)
    entries = [
        # Refused (correctly): its new target is the placed namesake's origin.
        {"name": "web", "check_type": "http", "target": "https://other.adv2.test/x"},
        {
            "name": "child",
            "check_type": "http",
            "target": "https://child.adv2.test/",
            "depends_on": "web",
        },
    ]
    result = await CheckTransferCoreService.bulk_import_checks(
        db, runner, entries, True, actor_is_admin=True
    )
    # Control: the refusal is web's own error.
    assert [e["check"] for e in result["errors"]][:1] == ["web"], result
    child = (
        await db.execute(
            select(Check).where(Check.agent_id == runner, Check.display_name == "child")
        )
    ).scalar_one()
    assert child.depends_on_check_id == own, result
    assert [e["check"] for e in result["errors"]] == ["web"], result
    assert result["not_linked"] == [], result
