"""Imports beside bulk deletes of checks, and an editor beside an import.

Imports and bulk deletes of checks run one at a time, so neither a padded
entry name nor overwritten entries in descending id order cross a bulk
delete; an import holds no lock on an entry it skips, so an editor pointing
a check at that entry is not refused; and an import unlinking a child beside
a bulk delete of the child and its old parent finishes.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.exceptions import (
    CheckBusyException,
    CheckNotFoundException,
    ValidationException,
)
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

OK = (CheckBusyException, CheckNotFoundException, ValidationException)


def _low() -> UUID:
    return UUID("00000000-0000-4000-8000-" + uuid4().hex[:12])


def _high() -> UUID:
    return UUID("ffffffff-ffff-4fff-bfff-" + uuid4().hex[:12])


async def _agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(worker_db: Any, agent_id: UUID, check_id: UUID, **kw: Any) -> None:
    async with worker_db() as s:
        s.add(make_check(agent_id=agent_id, id=check_id, **kw))
        await s.commit()


def _pause_after_key_share(
    monkeypatch: pytest.MonkeyPatch, seconds: float
) -> asyncio.Event:
    held = asyncio.Event()
    real = CheckCoreService.list_checks_for_agent

    async def paused(db: AsyncSession, agent_id: UUID) -> Any:
        rows = await real(db, agent_id)
        if not held.is_set():
            held.set()
            await asyncio.sleep(1.5)
        return rows

    monkeypatch.setattr(CheckCoreService, "list_checks_for_agent", paused)
    return held


async def _run_import(
    worker_db: Any,
    agent_id: UUID,
    entries: list[dict[str, Any]],
    overwrite: bool,
    errors: list[str],
) -> None:
    async with worker_db() as i:
        try:
            result = await CheckTransferCoreService.bulk_import_checks(
                i, agent_id, entries, overwrite, actor_is_admin=True
            )
            await i.commit()
        except OK:
            return
        except Exception as exc:
            errors.append("import: " + type(exc).__name__ + str(exc)[:300])
            return
    for err in [*result.get("errors", []), *result.get("not_linked", [])]:
        errors.append("import entry: " + str(err)[:300])


# -- 1. a whitespace-padded name escapes the up-front dependency lock --------


async def _padded_import_vs_bulk_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> list[str]:
    """Child c1 (low id, agent B) and parent P (high id, agent A). An
    overwrite import onto B links c1 to P by id; a bulk delete removes both."""
    child, parent = _low(), _high()
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    await _check(worker_db, a_id, parent)
    await _check(worker_db, b_id, child, display_name="c1")
    held = _pause_after_key_share(monkeypatch, 1.5)
    entries = [
        {
            "name": name,
            "check_type": "ping",
            "target": "192.0.2.7",
            "depends_on_check_id": str(parent),
        }
    ]
    errors: list[str] = []
    outcome: dict[str, Any] = {}

    async def run_bulk() -> None:
        await asyncio.wait_for(held.wait(), 10)
        async with worker_db() as b:
            outcome.update(
                await CheckCoreService.bulk_delete(
                    b, [child, parent], actor_is_admin=True
                )
            )
            await b.commit()

    await asyncio.wait_for(
        asyncio.gather(_run_import(worker_db, b_id, entries, True, errors), run_bulk()),
        30,
    )
    for err in [*outcome.get("errors", []), *outcome.get("not_linked", [])]:
        errors.append("bulk delete: " + str(err)[:300])
    return errors


async def test_padded_entry_name_import_vs_bulk_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CheckExport strips "c1 " to "c1" and overwrites c1, but
    `_existing_ids_linked` reads the raw name, so c1's dependency lock is
    taken late, after its row: the bulk delete crosses the import."""
    errors = await _padded_import_vs_bulk_delete(worker_db, monkeypatch, "c1 ")
    assert not errors, errors


async def test_unpadded_entry_name_import_vs_bulk_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _padded_import_vs_bulk_delete(worker_db, monkeypatch, "c1")
    assert not errors, errors


# -- 2. a skipped entry (overwrite off) holds its dependency lock -------------


async def _edit_beside_import(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    entry: dict[str, Any],
    overwrite: bool,
) -> tuple[str, list[str]]:
    """Agent B has c1, parent and x. An import onto B pauses; meanwhile an
    editor points x at c1 (a request, 5 s statement timeout)."""
    b_id = await _agent(worker_db)
    c1, parent, x = uuid4(), uuid4(), uuid4()
    await _check(worker_db, b_id, c1, display_name="c1")
    await _check(worker_db, b_id, parent, display_name="parent")
    await _check(worker_db, b_id, x, display_name="x")
    held = _pause_after_key_share(monkeypatch, 4.5)
    errors: list[str] = []
    verdict: list[str] = []

    async def run_edit() -> None:
        await asyncio.wait_for(held.wait(), 10)
        async with worker_db() as e:
            try:
                await CheckCoreService.update_check(
                    e, x, CheckUpdate(depends_on_check_id=c1), actor_is_admin=False
                )
                await e.commit()
                verdict.append("landed")
            except CheckBusyException:
                verdict.append("busy")

    await asyncio.wait_for(
        asyncio.gather(
            _run_import(worker_db, b_id, [entry], overwrite, errors), run_edit()
        ),
        30,
    )
    async with worker_db() as s:
        stored = (await s.execute(select(Check).where(Check.id == x))).scalar_one()
    assert (stored.depends_on_check_id == c1) == (verdict == ["landed"])
    return verdict[0], errors


async def test_skipped_entry_naming_a_parent_lets_edit_land(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """overwrite off: c1 is skipped, never linked, yet the import holds c1's
    dependency lock from its start, so the editor's write is refused."""
    verdict, errors = await _edit_beside_import(
        worker_db,
        monkeypatch,
        entry={
            "name": "c1",
            "check_type": "ping",
            "target": "192.0.2.7",
            "depends_on": "parent",
        },
        overwrite=False,
    )
    assert not errors, errors
    assert verdict == "landed", verdict


async def test_entry_naming_no_parent_lets_edit_land(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict, errors = await _edit_beside_import(
        worker_db,
        monkeypatch,
        entry={"name": "c1", "check_type": "ping", "target": "192.0.2.7"},
        overwrite=False,
    )
    assert not errors, errors
    assert verdict == "landed", verdict


# -- 3/4. overwrites against a bulk delete, the import holding a row first ---


def _pause_after_first_update(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    started = asyncio.Event()
    real = CheckCoreService.update_check

    async def paused(db: AsyncSession, check_id: UUID, data: Any, **kw: Any) -> Any:
        check = await real(db, check_id, data, **kw)
        if not started.is_set():
            started.set()
            await asyncio.sleep(1.5)
        return check

    monkeypatch.setattr(CheckCoreService, "update_check", paused)
    return started


async def _overwrite_vs_bulk_delete(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    b_id: UUID,
    entries: list[dict[str, Any]],
    delete_ids: list[UUID],
) -> list[str]:
    started = _pause_after_first_update(monkeypatch)
    errors: list[str] = []
    outcome: dict[str, Any] = {}

    async def run_bulk() -> None:
        await asyncio.wait_for(started.wait(), 10)
        async with worker_db() as b:
            outcome.update(
                await CheckCoreService.bulk_delete(b, delete_ids, actor_is_admin=True)
            )
            await b.commit()

    await asyncio.wait_for(
        asyncio.gather(_run_import(worker_db, b_id, entries, True, errors), run_bulk()),
        30,
    )
    for err in [*outcome.get("errors", []), *outcome.get("not_linked", [])]:
        errors.append("bulk delete: " + str(err)[:300])
    return errors


async def test_unlink_import_vs_bulk_delete_of_child_and_old_parent(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c1 (high id) depends on P (low id) now; the entry names none
    (depends_on: null), so the link pass unlinks it with no dependency lock
    taken up front. The import holds c1's row; the bulk delete holds P."""
    child, parent = _high(), _low()
    b_id = await _agent(worker_db)
    await _check(worker_db, b_id, parent, display_name="p")
    await _check(worker_db, b_id, child, display_name="c1", depends_on_check_id=parent)
    entries = [
        {"name": "c1", "check_type": "ping", "target": "192.0.2.7", "depends_on": None},
    ]
    errors = await _overwrite_vs_bulk_delete(
        worker_db, monkeypatch, b_id, entries, [child, parent]
    )
    assert not errors, errors


async def test_plain_overwrite_high_then_low_vs_bulk_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two overwritten entries naming no parent, in file order high id then
    low id; a bulk delete of both locks them in id order."""
    low, high = _low(), _high()
    b_id = await _agent(worker_db)
    await _check(worker_db, b_id, low, display_name="lo")
    await _check(worker_db, b_id, high, display_name="hi")
    entries = [
        {"name": "hi", "check_type": "ping", "target": "192.0.2.7"},
        {"name": "lo", "check_type": "ping", "target": "192.0.2.8"},
    ]
    errors = await _overwrite_vs_bulk_delete(
        worker_db, monkeypatch, b_id, entries, [low, high]
    )
    assert not errors, errors
