"""A request on an entry an overwriting import is linking.

A single delete or an edit of an entry the import will link or unlink waits
for the import or the import for it (the import takes the entry's dependency
lock before writing any row), never deadlocking; a delete of a check the
import leaves alone goes through.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import CheckBusyException, CheckNotFoundException
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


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


def _pause_before_links(monkeypatch: pytest.MonkeyPatch, pause: float) -> asyncio.Event:
    paused = asyncio.Event()
    real = CheckTransferCoreService._link_parents

    async def link(*args: Any, **kwargs: Any) -> Any:
        if not paused.is_set():
            paused.set()
            await asyncio.sleep(pause)
        return await real(*args, **kwargs)

    monkeypatch.setattr(CheckTransferCoreService, "_link_parents", link)
    return paused


Request = Callable[[AsyncSession, dict[str, UUID]], Awaitable[Any]]


async def _import_beside(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    request: Request,
    pause: float = 1.5,
) -> list[str]:
    a_id = await _agent(worker_db)
    b_id = await _agent(worker_db)
    ids = {
        "parent": await _check(worker_db, a_id, display_name="parent"),
        "other": await _check(worker_db, a_id, display_name="other"),
        "x2": await _check(worker_db, b_id, display_name="x2"),
        "free": await _check(worker_db, b_id, display_name="free"),
    }
    entries = [
        {
            "name": "x2",
            "check_type": "ping",
            "target": "192.0.2.8",
            "depends_on_check_id": str(ids["parent"]),
        },
    ]
    paused = _pause_before_links(monkeypatch, pause)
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

    async def run_request() -> None:
        await asyncio.wait_for(paused.wait(), 10)
        async with worker_db() as d:
            await d.execute(text("SET LOCAL statement_timeout = 5000"))
            try:
                await request(d, ids)
                await d.commit()
            except CheckBusyException, CheckNotFoundException:
                pass
            except Exception as exc:
                errors.append("request: " + type(exc).__name__ + str(exc)[:200])

    await asyncio.wait_for(asyncio.gather(run_import(), run_request()), 30)
    errors += [
        "import entry: " + str(e)[:200]
        for e in [*result.get("errors", []), *result.get("not_linked", [])]
    ]
    return errors


async def test_delete_of_a_check_the_import_leaves_alone(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def req(d: AsyncSession, ids: dict[str, UUID]) -> None:
        await CheckCoreService.delete_check(d, ids["free"], actor_is_admin=True)

    assert not await _import_beside(worker_db, monkeypatch, req)


async def test_single_delete_of_the_entry_being_linked(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def req(d: AsyncSession, ids: dict[str, UUID]) -> None:
        await CheckCoreService.delete_check(d, ids["x2"], actor_is_admin=True)

    errors = await _import_beside(worker_db, monkeypatch, req)
    assert not errors, errors


async def test_edit_of_the_entry_being_linked(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def req(d: AsyncSession, ids: dict[str, UUID]) -> None:
        await CheckCoreService.update_check(
            d,
            ids["x2"],
            CheckUpdate(depends_on_check_id=ids["other"]),
            actor_is_admin=True,
        )

    errors = await _import_beside(worker_db, monkeypatch, req)
    assert not errors, errors


async def test_single_delete_of_the_entry_being_linked_soon(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The import reaches the link within the request's deadlock_timeout: the
    request is the side PostgreSQL kills, a 500 where busy was due."""

    async def req(d: AsyncSession, ids: dict[str, UUID]) -> None:
        await CheckCoreService.delete_check(d, ids["x2"], actor_is_admin=True)

    errors = await _import_beside(worker_db, monkeypatch, req, pause=0.3)
    assert not errors, errors
