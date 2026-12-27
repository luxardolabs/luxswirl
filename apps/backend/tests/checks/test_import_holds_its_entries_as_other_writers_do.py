"""An overwriting import beside a request on two of the checks it overwrites: one
waits for the other, whatever the order of the file and whatever its entries name."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import CheckBusyException, CheckNotFoundException
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _site(worker_db: Any) -> dict[str, UUID]:
    """`top` and, under it, `first` and `last`, in the order of their ids."""
    async with worker_db() as s:
        agent = make_agent(approval_status="active")
        s.add(agent)
        await s.flush()
        top = make_check(agent_id=agent.id, display_name="top")
        s.add(top)
        await s.flush()
        below = [
            make_check(agent_id=agent.id, display_name=n, depends_on_check_id=top.id)
            for n in ("a", "b")
        ]
        s.add_all(below)
        await s.flush()
        for name, check in zip(
            ("first", "last"), sorted(below, key=lambda c: c.id), strict=True
        ):
            check.display_name = name
        ids = {c.display_name: c.id for c in (top, *below)} | {"agent": agent.id}
        await s.commit()
        return ids


async def _beside_an_import(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    ids: dict[str, UUID],
    entries: list[dict[str, Any]],
    request: Callable[[AsyncSession], Awaitable[Any]],
) -> tuple[str, dict[str, Any]]:
    """How `request`, made once the import's first entry is written, ended, and what
    the import, which writes its next one half a second later, answered."""
    first_written = asyncio.Event()
    real = CheckTransferCoreService._import_one

    async def one(*args: Any, **kwargs: Any) -> Any:
        if first_written.is_set():
            await asyncio.sleep(0.5)
        outcome = await real(*args, **kwargs)
        first_written.set()
        return outcome

    monkeypatch.setattr(CheckTransferCoreService, "_import_one", staticmethod(one))

    async def run_import() -> dict[str, Any]:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL statement_timeout = 0"))
            answer = await CheckTransferCoreService.bulk_import_checks(
                s, ids["agent"], entries, True, actor_is_admin=True
            )
            await s.commit()
            return answer

    async def run_request() -> str:
        await asyncio.wait_for(first_written.wait(), 10)
        async with worker_db() as s:
            await s.execute(text("SET LOCAL statement_timeout = 5000"))
            try:
                await request(s)
                await s.commit()
            except CheckBusyException:
                return "busy"
            except CheckNotFoundException:
                return "gone"
            return "done"

    imported, asked = await asyncio.wait_for(
        asyncio.gather(run_import(), run_request()), 30
    )
    return asked, imported


def _entry(name: str, **more: Any) -> dict[str, Any]:
    return {"name": name, "check_type": "ping", "target": "192.0.2.7", **more}


@pytest.mark.parametrize("names_parent", [True, False], ids=["named", "unnamed"])
@pytest.mark.parametrize("dependent", ["first", "last"])
async def test_beside_the_delete_of_a_check_it_overwrites_with_its_dependent(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    dependent: str,
    names_parent: bool,
) -> None:
    ids = await _site(worker_db)
    low, top = _entry(dependent), _entry("top")
    if names_parent:
        low["depends_on"], top["depends_on"] = "top", None

    asked, imported = await _beside_an_import(
        worker_db,
        monkeypatch,
        ids,
        [low, top],
        lambda s: CheckCoreService.delete_check(s, ids["top"], actor_is_admin=True),
    )

    assert asked in ("done", "busy")
    assert (imported["updated"], imported["errors"]) == (2, [])


@pytest.mark.parametrize("order", [("first", "last"), ("last", "first")])
async def test_beside_a_save_that_detaches_the_checks_it_overwrites(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    ids = await _site(worker_db)

    asked, imported = await _beside_an_import(
        worker_db,
        monkeypatch,
        ids,
        [_entry(name, depends_on="top") for name in order],
        lambda s: CheckDependencyCoreService.set_dependents(
            s,
            ids["top"],
            [],
            actor_is_admin=True,
            detachable=[ids["first"], ids["last"]],
        ),
    )

    assert asked in ("done", "busy")
    assert (imported["updated"], imported["errors"]) == (2, [])
