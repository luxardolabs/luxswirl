"""The dependency locks of many checks are taken in one statement, in id order, and a
write that does not get them all in time is answered busy."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.check_crud import CheckCRUD
from app.db.database import engine
from app.main import app
from app.models.check_model import Check
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, text

pytestmark = pytest.mark.integration

IDS = [UUID(int=(n << 100) | n) for n in range(1, 6)]
_HELD = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
    " AND pid = :pid"
)


@asynccontextmanager
async def _holding(worker_db: Any, *check_ids: UUID) -> AsyncIterator[Any]:
    async with worker_db() as s:
        assert await CheckCRUD.hold_dependency(s, check_ids)
        yield s
        await s.rollback()


@pytest.mark.parametrize("nth", [0, 2, 4])
async def test_the_locks_are_taken_in_id_order(worker_db: Any, nth: int) -> None:
    async with worker_db() as s, _holding(worker_db, IDS[nth]) as other:
        pid = await s.scalar(select(func.pg_backend_pid()))
        taking = asyncio.create_task(CheckCRUD.hold_dependency(s, IDS[::-1]))
        # Until it waits for the one that is held.
        for _ in range(100):
            await asyncio.sleep(0.02)
            if await other.scalar(
                text("SELECT :pid IN (SELECT pid FROM pg_locks WHERE NOT granted)"),
                {"pid": pid},
            ):
                break
        held = await other.scalar(_HELD, {"pid": pid})
        await other.rollback()
        assert await taking is True
        assert held == nth
        assert await s.scalar(_HELD, {"pid": pid}) == len(IDS)
        await s.rollback()


async def test_waits_that_together_pass_the_statement_timeout_are_busy(
    worker_db: Any,
) -> None:
    """Each is within a request's wait, 0.6 s here."""
    async with (
        _holding(worker_db, IDS[0]) as first,
        _holding(worker_db, IDS[1]),
        worker_db() as s,
    ):
        await s.execute(text("SET LOCAL statement_timeout = 1000"))
        taking = asyncio.create_task(CheckCRUD.hold_dependency(s, IDS))
        await asyncio.sleep(0.45)
        await first.rollback()
        assert await taking is False
        # The transaction goes on, with none of them held.
        pid = await s.scalar(select(func.pg_backend_pid()))
        assert await s.scalar(_HELD, {"pid": pid}) == 0


@pytest.mark.parametrize("as_admin", [True, False], ids=["admin", "editor"])
async def test_a_toggle_of_linked_checks_takes_their_locks_in_one_statement(
    worker_db: Any, as_admin: bool
) -> None:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.flush()
        parent = make_check(agent_id=agent.id)
        s.add(parent)
        await s.flush()
        below = [
            make_check(agent_id=agent.id, depends_on_check_id=parent.id)
            for _ in range(40)
        ]
        s.add_all(below)
        await s.commit()
        ids = [parent.id, *(check.id for check in below)]
    locks: list[str] = []

    def note(*args: Any) -> None:
        if "pg_advisory_xact_lock" in args[2]:
            locks.append(args[2])

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        async with worker_db() as s:
            told = await CheckCoreService.bulk_set_enabled(
                s, ids, enabled=False, actor_is_admin=as_admin
            )
            await s.commit()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)

    assert told["success_count"] == len(ids)
    assert len(locks) == 1, len(locks)


@pytest_asyncio.fixture
async def editor(worker_db: Any) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with worker_db() as s:
        user = make_user(role="editor")
        s.add(user)
        await s.flush()
        _, token = await AuthCoreService().create_session(s, user.id)
        await s.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"HX-Request": "true"},
        cookies={settings.security.session_cookie_name: token},
    ) as client:
        yield client
    limiter.reset()


@pytest.mark.parametrize("action", ["enable", "disable"])
async def test_the_page_says_that_a_bulk_change_found_a_check_busy(
    worker_db: Any, editor: AsyncClient, action: str
) -> None:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.flush()
        parent = make_check(agent_id=agent.id, enabled=action == "disable")
        s.add(parent)
        await s.flush()
        child = make_check(
            agent_id=agent.id, depends_on_check_id=parent.id, enabled=parent.enabled
        )
        s.add(child)
        await s.commit()
    form = {
        "action": action,
        "select_all": "false",
        "check_ids": [str(parent.id), str(uuid4()), str(child.id)],
    }

    async with _holding(worker_db, child.id):
        busy = await editor.post("/checks/bulk-action", data=form)
    async with worker_db() as s:
        unchanged = set(await s.scalars(select(Check.enabled)))
    after = await editor.post("/checks/bulk-action", data=form)
    async with worker_db() as s:
        changed = set(await s.scalars(select(Check.enabled)))

    # A toast, nothing swapped, and the selection kept to be sent again.
    assert busy.status_code == 409
    assert "nothing was changed. Try again." in busy.headers["HX-Trigger"]
    assert "bulkActionComplete" not in busy.headers["HX-Trigger"]
    assert busy.headers["HX-Reswap"] == "none"
    assert unchanged == {action == "disable"}
    assert after.status_code == 200, after.text
    assert "2 checks" in after.headers["HX-Trigger"]
    assert changed == {action == "enable"}
