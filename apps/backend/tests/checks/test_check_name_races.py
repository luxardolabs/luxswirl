"""A name another writer takes between a write's name check and its flush is
refused by the constraint as the name check refuses it: a 409 naming the
name, and a bulk run goes on. The migration numbers legacy names of every
shape into names the constraint takes."""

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
    spec = importlib.util.spec_from_file_location("adv_names", _REVISION)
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


async def _never_taken(*_a: object, **_k: object) -> bool:
    # The pre-check reads before a concurrent writer commits the name.
    return False


async def _names(db: AsyncSession, agent_id: UUID) -> list[str]:
    return sorted(
        (
            await db.execute(
                select(Check.display_name).where(Check.agent_id == agent_id)
            )
        ).scalars()
    )


async def test_bulk_move_race_refuses_that_check_alone(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _agent(db, "adv-move-from")
    target = await _agent(db, "adv-move-to")
    await _check(db, target, "shared")
    clash = await _check(db, source, "shared")
    free = await _check(db, source, "only-here")
    monkeypatch.setattr(CheckCRUD, "name_taken", staticmethod(_never_taken))
    outcome = await CheckCoreService.bulk_modify(
        db, [clash, free], CheckUpdate(), new_agent_id=target, actor_is_admin=False
    )
    # control
    assert outcome["success_count"] + outcome["failure_count"] == 2
    # attack
    assert (outcome["success_count"], outcome["failure_count"]) == (1, 1)
    db.expire_all()
    assert await _names(db, target) == ["only-here", "shared"]
    assert await _names(db, source) == ["shared"]
    assert "already has a check named 'shared'" in outcome["errors"][0]


async def test_bulk_in_place_rename_race_refuses_that_check_alone(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = await _agent(db, "adv-rename-race")
    first = await _check(db, agent_id, "a")
    second = await _check(db, agent_id, "b")
    monkeypatch.setattr(CheckCRUD, "name_taken", staticmethod(_never_taken))
    outcome = await CheckCoreService.bulk_modify(
        db,
        [first, second],
        CheckUpdate(display_name="same", interval_seconds=77),
        actor_is_admin=False,
    )
    assert outcome["success_count"] + outcome["failure_count"] == 2
    assert (outcome["success_count"], outcome["failure_count"]) == (1, 1)
    db.expire_all()
    rows = {
        c.id: (c.display_name, c.interval_seconds)
        for c in (
            await db.execute(select(Check).where(Check.agent_id == agent_id))
        ).scalars()
    }
    # The refused check keeps all of its old settings (no partial write).
    assert rows[first] == ("same", 77)
    assert rows[second] == ("b", 60)
    assert "already has a check named 'same'" in outcome["errors"][0]


async def test_single_rename_race_is_a_409_not_an_integrity_error(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = await _agent(db, "adv-single-race")
    await _check(db, agent_id, "taken")
    mine = await _check(db, agent_id, "mine")
    # control: a free rename works
    ok = await CheckCoreService.update_check(
        db, mine, CheckUpdate(display_name="mine2")
    )
    assert ok.display_name == "mine2"
    monkeypatch.setattr(CheckCRUD, "name_taken", staticmethod(_never_taken))
    # As a web edit or admin PATCH runs it: no savepoint around it.
    with pytest.raises(CheckNameTakenException):
        await CheckCoreService.update_check(db, mine, CheckUpdate(display_name="taken"))


async def test_create_race_through_create_check_is_a_409(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = await _agent(db, "adv-create-race")
    await _check(db, agent_id, "web")
    made = await CheckCoreService.create_check(
        db,
        agent_id,
        CheckCreate(display_name="other", check_type="ping", target="127.0.0.1"),
    )
    assert made.display_name == "other"
    monkeypatch.setattr(CheckCRUD, "name_taken", staticmethod(_never_taken))
    with pytest.raises(CheckNameTakenException):
        await CheckCoreService.create_check(
            db,
            agent_id,
            CheckCreate(display_name="web", check_type="ping", target="127.0.0.1"),
        )
    # The session goes on after the refused insert.
    assert await _names(db, agent_id) == ["other", "web"]


async def test_migration_on_legacy_shapes(db: AsyncSession) -> None:
    await db.execute(
        text("ALTER TABLE checks DROP CONSTRAINT uq_checks_agent_id_display_name")
    )
    agent_id = await _agent(db, "adv-migrate")
    long_name = "x" * 255
    long_numbered = "y" * 250 + " (12)"  # 255 chars, ends in a number
    shapes = [
        long_name,
        long_name,
        long_name,
        long_numbered,
        long_numbered,
        "web (2)",
        "web (2)",
        "web",
        "web",
        "Web",
        "web ",
        " (3)",
        " (3)",
        "a (1234567)",
        "a (1234567)",
    ]
    ids = []
    for i, name in enumerate(shapes):
        ids.append(await _check(db, agent_id, name))
        await db.execute(
            text(
                "UPDATE checks SET created_at = now() - make_interval(secs => :s)"
                " WHERE id = :id"
            ),
            {"s": 1000 - i, "id": ids[-1]},
        )
    revision = _revision()
    await db.run_sync(lambda s: revision.number_duplicates(s.connection()))
    db.expire_all()
    names = await _names(db, agent_id)
    assert len(names) == len(shapes)
    assert len(set(names)) == len(names), names
    assert all(len(n) <= 255 for n in names)
    for kept in ("Web", "web ", "web", "web (2)", long_name):
        assert kept in names
    await db.execute(
        text(
            "ALTER TABLE checks ADD CONSTRAINT uq_checks_agent_id_display_name"
            " UNIQUE (agent_id, display_name)"
        )
    )
