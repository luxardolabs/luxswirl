"""An import beside a single delete of a parent, and a bulk delete's set-aside checks.

An import linking entries to a parent a single delete removes never
deadlocks: it takes the dependency lock on every parent it names before any
entry's row. A check a non-admin's bulk delete set aside as synthetic is
refused, never judged again, so one retyped meanwhile is not removed
without its dependency lock.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import CheckBusyException, CheckNotFoundException
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.models.check_model import Check
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SCRIPT = "async def run(page):\n    await page.goto('https://example.invalid')\n"


async def _agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(worker_db: Any, agent_id: UUID, **kw: Any) -> UUID:
    async with worker_db() as s:
        check = make_check(agent_id=agent_id, **kw)
        s.add(check)
        await s.commit()
        return check.id


async def _exists(worker_db: Any, check_id: UUID) -> bool:
    async with worker_db() as s:
        return (
            await s.scalar(select(Check.id).where(Check.id == check_id))
        ) is not None


def _pause_before_links(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The import pauses after every entry is written, before its first link."""
    paused = asyncio.Event()
    real = CheckTransferCoreService._link_parents

    async def link(*args: Any, **kwargs: Any) -> Any:
        if not paused.is_set():
            paused.set()
            await asyncio.sleep(1.5)
        return await real(*args, **kwargs)

    monkeypatch.setattr(CheckTransferCoreService, "_link_parents", link)
    return paused


async def _import_beside_single_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, *, link_to_deleted: bool
) -> list[str]:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    parent = await _check(worker_db, a_id, display_name="parent")
    other_parent = await _check(worker_db, a_id, display_name="other-parent")
    # x depends on the parent already; the import overwrites x's settings.
    await _check(worker_db, b_id, display_name="x", depends_on_check_id=parent)
    await _check(worker_db, b_id, display_name="x2")
    entries = [
        {"name": "x", "check_type": "ping", "target": "192.0.2.7"},
        {
            "name": "x2",
            "check_type": "ping",
            "target": "192.0.2.8",
            "depends_on_check_id": str(parent if link_to_deleted else other_parent),
        },
    ]
    paused = _pause_before_links(monkeypatch)
    errors: list[str] = []
    result: dict[str, Any] = {}

    async def run_import() -> None:
        async with worker_db() as i:
            await i.execute(text("SET LOCAL statement_timeout = 0"))
            try:
                result.update(
                    await CheckTransferCoreService.bulk_import_checks(
                        i, b_id, entries, True, actor_is_admin=True
                    )
                )
                await i.commit()
            except Exception as exc:
                errors.append("import: " + type(exc).__name__ + str(exc)[:200])

    async def run_delete() -> None:
        await asyncio.wait_for(paused.wait(), 10)
        # A request: the web pool's 5 s statement timeout.
        async with worker_db() as d:
            await d.execute(text("SET LOCAL statement_timeout = 5000"))
            try:
                await CheckCoreService.delete_check(d, parent, actor_is_admin=True)
                await d.commit()
            except CheckBusyException, CheckNotFoundException:
                pass
            except Exception as exc:
                errors.append("delete: " + type(exc).__name__ + str(exc)[:200])

    await asyncio.wait_for(asyncio.gather(run_import(), run_delete()), 30)
    errors += [
        "import entry: " + str(e)[:200]
        for e in [*result.get("errors", []), *result.get("not_linked", [])]
    ]
    return errors


async def test_import_linking_elsewhere_beside_single_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _import_beside_single_delete(
        worker_db, monkeypatch, link_to_deleted=False
    )
    assert not errors, errors


async def test_import_linking_to_parent_beside_its_single_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _import_beside_single_delete(
        worker_db, monkeypatch, link_to_deleted=True
    )
    assert not errors, errors


# -- 2. a non-admin bulk delete and a check retyped off synthetic mid-job ------


async def _bulk_delete_with_retype(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, *, retype: bool
) -> tuple[bool, list[set[UUID]]]:
    agent_id = await _agent(worker_db)
    synth = await _check(
        worker_db,
        agent_id,
        display_name="synth",
        check_type="synthetic",
        target="https://example.invalid",
        script_code=SCRIPT,
    )
    plain = await _check(worker_db, agent_id, display_name="plain")
    locked: list[set[UUID]] = []
    real = CheckDependencyCRUD.hold_dependency

    async def hold(db: AsyncSession, check_ids: Any, **kw: Any) -> bool:
        locked.append(set(check_ids))
        if retype and len(locked) == 1:
            # An admin retypes the synthetic check to http and commits,
            # between the job's unlocked read and its locked one.
            async with worker_db() as s:
                await s.execute(
                    update(Check)
                    .where(Check.id == synth)
                    .values(check_type="http", script_code=None)
                )
                await s.commit()
        return await real(db, check_ids, **kw)

    monkeypatch.setattr(CheckDependencyCRUD, "hold_dependency", hold)
    async with worker_db() as job:
        await job.execute(text("SET LOCAL statement_timeout = 0"))
        await CheckCoreService.bulk_delete(job, [plain, synth], actor_is_admin=False)
        await job.commit()
    deleted = not await _exists(worker_db, synth)
    if deleted:
        assert any(synth in ids for ids in locked), (
            f"the bulk delete removed {synth} without its dependency lock: {locked}"
        )
    return deleted, locked


async def test_synthetic_left_alone(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted, _ = await _bulk_delete_with_retype(worker_db, monkeypatch, retype=False)
    assert not deleted


async def test_check_retyped_off_synthetic_mid_job_is_refused(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _bulk_delete_with_retype(worker_db, monkeypatch, retype=True)
