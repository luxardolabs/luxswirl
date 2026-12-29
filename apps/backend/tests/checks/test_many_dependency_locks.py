"""The dependency locks of many checks are taken in id order and in few statements, never
more than the database has room for, and a write that does not get them all in time is
answered busy."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import CheckBusyException
from app.core.rate_limit import limiter
from app.crud import check_dependency_crud
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.db.database import engine
from app.main import app
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, text

pytestmark = pytest.mark.integration

IDS = [UUID(int=(n << 100) | n) for n in range(1, 6)]
_ALL_HELD = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
    " AND pid = :pid"
)
_HELD = text(_ALL_HELD)
_CHECKS_HELD = text(
    f"{_ALL_HELD} AND classid::bigint = {check_dependency_crud._CHECK_DEPENDENCY_LOCK_CLASS}"
)
# More than a write holds one by one, each in a slot of its own: 0 to 299.
MANY = [UUID(int=(7 << 100) | slot) for slot in range(300)]


@asynccontextmanager
async def _holding(worker_db: Any, *check_ids: UUID) -> AsyncIterator[Any]:
    async with worker_db() as s:
        assert await CheckDependencyCRUD.hold_dependency(s, check_ids)
        yield s
        await s.rollback()


@pytest.mark.parametrize("nth", [0, 2, 4])
async def test_the_locks_are_taken_in_id_order(worker_db: Any, nth: int) -> None:
    async with worker_db() as s, _holding(worker_db, IDS[nth]) as other:
        pid = await s.scalar(select(func.pg_backend_pid()))
        taking = asyncio.create_task(CheckDependencyCRUD.hold_dependency(s, IDS[::-1]))
        # Until it waits for the one that is held.
        for _ in range(100):
            await asyncio.sleep(0.02)
            if await other.scalar(
                text("SELECT :pid IN (SELECT pid FROM pg_locks WHERE NOT granted)"),
                {"pid": pid},
            ):
                break
        held = await other.scalar(_CHECKS_HELD, {"pid": pid})
        await other.rollback()
        assert await taking is True
        assert held == nth
        assert await s.scalar(_CHECKS_HELD, {"pid": pid}) == len(IDS)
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
        taking = asyncio.create_task(CheckDependencyCRUD.hold_dependency(s, IDS))
        await asyncio.sleep(0.45)
        await first.rollback()
        assert await taking is False
        # The transaction goes on, with none of them held.
        pid = await s.scalar(select(func.pg_backend_pid()))
        assert await s.scalar(_HELD, {"pid": pid}) == 0


@pytest.mark.parametrize("as_admin", [True, False], ids=["admin", "editor"])
async def test_a_toggle_of_linked_checks_takes_their_locks_in_two_statements(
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
    # Their slots, then the checks.
    assert len(locks) == 2, len(locks)


async def _family(worker_db: Any, children: int) -> list[UUID]:
    """A check and the checks that depend on it, by id: the one above first."""
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.flush()
        parent = make_check(agent_id=agent.id)
        s.add(parent)
        await s.flush()
        below = [
            make_check(agent_id=agent.id, depends_on_check_id=parent.id)
            for _ in range(children)
        ]
        s.add_all(below)
        await s.commit()
        return [parent.id, *(check.id for check in below)]


async def test_a_toggle_of_many_linked_checks_leaves_room_for_other_locks(
    worker_db: Any,
) -> None:
    ids = await _family(worker_db, 2_000)
    async with worker_db() as s:
        told = await CheckCoreService.bulk_set_enabled(
            s, ids, enabled=False, actor_is_admin=True
        )
        pid = await s.scalar(select(func.pg_backend_pid()))
        held = await s.scalar(_HELD, {"pid": pid})
        await s.commit()

    assert told["success_count"] == len(ids)
    assert held <= 1_024


async def _gets(worker_db: Any, check_ids: list[UUID], **kw: Any) -> bool:
    """Whether a write gets the locks in a short wait."""
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 500"))
        got = await CheckDependencyCRUD.hold_dependency(s, check_ids, **kw)
        await s.rollback()
        return got


async def test_a_write_of_many_and_one_of_few_keep_each_other_out(
    worker_db: Any,
) -> None:
    shared, free = MANY[7], UUID(int=(7 << 100) | 900)
    async with _holding(worker_db, *MANY):
        beside_many = [
            await _gets(worker_db, ids) for ids in ([shared], [free], MANY[100:])
        ]
    async with _holding(worker_db, shared):
        beside_one = [
            await _gets(worker_db, ids) for ids in (MANY, MANY[8:], [shared], [free])
        ]

    assert beside_many == [False, True, False]
    assert beside_one == [False, True, False, True]


async def test_a_bulk_delete_of_some_hundred_holds_up_no_other_check(
    worker_db: Any,
) -> None:
    """Each of its checks alone, though another is in the same slot."""
    in_a_slot_of_theirs = UUID(int=(8 << 100) | 7)
    async with worker_db() as s:
        assert await CheckDependencyCRUD.hold_dependency(s, MANY, in_bulk_write=True)
        others = await _gets(worker_db, [in_a_slot_of_theirs])
        its_own = await _gets(worker_db, [MANY[7]])
        await s.rollback()

    assert (others, its_own) == (True, False)


async def test_a_check_may_be_pointed_at_one_a_bulk_modify_holds(
    worker_db: Any,
) -> None:
    ids = await _family(worker_db, 1)
    async with worker_db() as s:
        parent = await s.get(Check, ids[0])
        other = make_check(agent_id=parent.agent_id)
        s.add(other)
        await s.commit()
    async with worker_db() as job:
        await job.execute(text("SET LOCAL statement_timeout = 0"))
        told = await CheckCoreService.bulk_modify(
            job, ids, CheckUpdate(interval_seconds=77), actor_is_admin=True
        )
        async with worker_db() as s:
            await CheckCoreService.update_check(
                s,
                other.id,
                CheckUpdate(depends_on_check_id=ids[0]),
                actor_is_admin=False,
            )
            await s.commit()
        # A delete of one it holds waits for it, and is told so.
        async with worker_db() as s:
            with pytest.raises(CheckBusyException):
                await CheckCoreService.delete_check(s, ids[0], actor_is_admin=True)
            await s.rollback()
        await job.commit()

    assert told["success_count"] == 2, told
    async with worker_db() as s:
        stored = {check.id: check for check in await s.scalars(select(Check))}
    assert stored[other.id].depends_on_check_id == ids[0]
    assert [stored[check_id].interval_seconds for check_id in ids] == [77, 77]


@pytest.mark.parametrize("held", [0, 1], ids=["all-got", "one-held"])
async def test_a_long_change_leaves_no_lock_on_its_connection(
    worker_db: Any, held: int
) -> None:
    ids = await _family(worker_db, 2)
    async with worker_db() as s, _holding(worker_db, *ids[:held]):
        await s.execute(text("SET LOCAL statement_timeout = 500"))
        pid = await s.scalar(select(func.pg_backend_pid()))
        if held:
            with pytest.raises(CheckBusyException):
                await CheckDependencyCoreService.hold_for_long_change(s, ids)
        else:
            await CheckDependencyCoreService.hold_for_long_change(s, ids)
        # The transaction goes on.
        assert await s.scalar(_HELD, {"pid": pid}) == 0
        await s.commit()


async def test_a_long_change_that_fails_closes_its_connection(worker_db: Any) -> None:
    async with worker_db() as s:
        pid = await s.scalar(select(func.pg_backend_pid()))
        with pytest.raises(ZeroDivisionError):
            async with CheckDependencyCRUD.dependency_held_for(s, IDS):
                assert await s.scalar(_CHECKS_HELD, {"pid": pid}) == len(IDS)
                raise ZeroDivisionError
        await s.rollback()

    # Another write gets them once the server has seen the connection end.
    async with worker_db() as s:
        assert await CheckDependencyCRUD.hold_dependency(s, IDS)
        await s.rollback()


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
