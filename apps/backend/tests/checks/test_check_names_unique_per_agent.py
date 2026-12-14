"""One check of a name on each agent.

An import merges by name and the metrics name a check by its agent and name, so
create, clone, rename and a bulk move refuse a name the agent's other check has
(409, CHECK_NAME_TAKEN), the constraint refuses one taken meanwhile, and the
migration numbers the duplicates stored before it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from uuid import UUID

import pytest
from app.core.exceptions import CheckNameTakenException
from app.crud.check_crud import CheckCRUD
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "027_check_names_unique_per_agent.py"
)


def _revision() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_names_unique", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _agent(db: AsyncSession, name: str) -> UUID:
    agent = make_agent(agent_name=name)
    db.add(agent)
    await db.flush()
    return agent.id


async def _check(db: AsyncSession, agent_id: UUID, name: str) -> UUID:
    check = make_check(agent_id=agent_id, display_name=name)
    db.add(check)
    await db.flush()
    return check.id


def _create(name: str) -> CheckCreate:
    return CheckCreate(display_name=name, check_type="ping", target="127.0.0.1")


async def test_a_create_refuses_a_name_its_agent_has(db: AsyncSession) -> None:
    agent_id = await _agent(db, "names-create")
    other_id = await _agent(db, "names-create-other")
    await _check(db, agent_id, "web")
    with pytest.raises(CheckNameTakenException) as refused:
        await CheckCoreService.create_check(db, agent_id, _create("web"))
    assert refused.value.status_code == 409
    assert refused.value.error_code == "CHECK_NAME_TAKEN"
    # Another agent's check may have it.
    made = await CheckCoreService.create_check(db, other_id, _create("web"))
    assert made.display_name == "web"


async def test_a_clone_onto_the_same_agent_needs_a_name_of_its_own(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db, "names-clone")
    source = await _check(db, agent_id, "api")
    with pytest.raises(CheckNameTakenException):
        await CheckCoreService.clone_check(db, source, agent_id)
    cloned = await CheckCoreService.clone_check(
        db, source, agent_id, CheckUpdate(display_name="api-clone")
    )
    assert cloned.display_name == "api-clone"


async def test_a_rename_refuses_a_taken_name_and_keeps_its_own(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db, "names-rename")
    await _check(db, agent_id, "db")
    renamed = await _check(db, agent_id, "cache")
    with pytest.raises(CheckNameTakenException):
        await CheckCoreService.update_check(db, renamed, CheckUpdate(display_name="db"))
    # Sending its own name again changes nothing and is no conflict.
    kept = await CheckCoreService.update_check(
        db, renamed, CheckUpdate(display_name="cache", interval_seconds=120)
    )
    assert (kept.display_name, kept.interval_seconds) == ("cache", 120)


async def test_a_bulk_move_refuses_only_the_check_whose_name_the_target_has(
    db: AsyncSession,
) -> None:
    source = await _agent(db, "names-move-from")
    target = await _agent(db, "names-move-to")
    await _check(db, target, "shared")
    clash = await _check(db, source, "shared")
    free = await _check(db, source, "only-here")
    outcome = await CheckCoreService.bulk_modify(
        db, [clash, free], CheckUpdate(), new_agent_id=target, actor_is_admin=False
    )
    assert outcome["success_count"] == 1
    assert outcome["failure_count"] == 1
    assert "already has a check named 'shared'" in outcome["errors"][0]
    rows = {
        c.id: c.agent_id
        for c in (
            await db.execute(select(Check).where(Check.id.in_([clash, free])))
        ).scalars()
    }
    assert rows == {clash: source, free: target}


async def test_a_bulk_rename_to_one_name_changes_the_first_check_alone(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db, "names-bulk-rename")
    first = await _check(db, agent_id, "a")
    second = await _check(db, agent_id, "b")
    outcome = await CheckCoreService.bulk_modify(
        db, [first, second], CheckUpdate(display_name="same"), actor_is_admin=False
    )
    assert (outcome["success_count"], outcome["failure_count"]) == (1, 1)
    names = sorted(
        (
            await db.execute(
                select(Check.display_name).where(Check.agent_id == agent_id)
            )
        ).scalars()
    )
    assert names == ["b", "same"]


async def test_the_constraint_refuses_a_name_taken_meanwhile_and_the_session_goes_on(
    db: AsyncSession,
) -> None:
    """A create whose name another request took after its check (here, a row
    written past the check) is a 409, and the session stays usable."""
    agent_id = await _agent(db, "names-race")
    await _check(db, agent_id, "late")
    with pytest.raises(CheckNameTakenException):
        await CheckCRUD.add_check(
            db, make_check(agent_id=agent_id, display_name="late")
        )
    assert await CheckCRUD.name_taken(db, agent_id, "late", except_id=None)


async def test_the_migration_numbers_the_duplicates_and_keeps_the_oldest(
    db: AsyncSession,
) -> None:
    await db.execute(
        text("ALTER TABLE checks DROP CONSTRAINT uq_checks_agent_id_display_name")
    )
    agent_id = await _agent(db, "names-migrate")
    other_id = await _agent(db, "names-migrate-other")
    oldest = await _check(db, agent_id, "web")
    second = await _check(db, agent_id, "web")
    third = await _check(db, agent_id, "web")
    # A number already taken is passed over; another agent's name is its own.
    await _check(db, agent_id, "web (2)")
    elsewhere = await _check(db, other_id, "web")
    await db.execute(
        text(
            "UPDATE checks SET created_at = now() - make_interval(secs => :s)"
            " WHERE id = :id"
        ),
        [{"s": 30, "id": oldest}, {"s": 20, "id": second}, {"s": 10, "id": third}],
    )

    revision = _revision()
    await db.run_sync(lambda s: revision.number_duplicates(s.connection()))
    db.expire_all()

    names = {
        c.id: c.display_name
        for c in (
            await db.execute(
                select(Check).where(Check.id.in_([oldest, second, third, elsewhere]))
            )
        ).scalars()
    }
    assert names == {
        oldest: "web",
        second: "web (3)",
        third: "web (4)",
        elsewhere: "web",
    }
    # The names now hold the constraint the upgrade adds next.
    await db.execute(
        text(
            "ALTER TABLE checks ADD CONSTRAINT uq_checks_agent_id_display_name"
            " UNIQUE (agent_id, display_name)"
        )
    )
