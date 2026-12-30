"""A dry run beside other writers: it answers busy when one holds what it needs, never
that a check would fail, and what it holds itself keeps nobody waiting for long."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import AuthorizationException, CheckBusyException
from app.core.rate_limit import limiter
from app.crud import dry_run_crud
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.dry_run_crud import DryRunCRUD
from app.db.database import get_engine
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.agent_reports import agent_report, check_result, send_report
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration

# Those on a check and on a slot of checks, as `CheckDependencyCRUD` takes them.
_DEPENDENCY_LOCKS = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
    " AND classid::bigint IN (1826301561, 1826301575) AND database ="
    " (SELECT oid FROM pg_database WHERE datname = current_database())"
)
PING = {"check_type": "ping", "target": "127.0.0.1"}


class _Deadlock(Exception):
    sqlstate = "40P01"


async def _site(maker: Any, checks: int) -> tuple[UUID, list[UUID], str, str]:
    """An agent with so many checks and a scan of as many hosts, and a token."""
    async with maker() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        made = [
            make_check(agent_id=agent.id, display_name=f"c{n:04}", **PING)
            for n in range(checks)
        ]
        s.add_all(made)
        job = Job(
            job_type=JobType.NETWORK_SCAN,
            agent_id=agent.id,
            status=JobStatus.COMPLETED,
            params={},
            result={
                "discovered_hosts": [
                    {"ip": f"127.1.{n // 250}.{n % 250 + 1}", "open_ports": []}
                    for n in range(checks)
                ]
            },
        )
        s.add(job)
        _, token = await make_mcp_token(s, "admin", ["*"])
        await s.commit()
        return agent.id, sorted(c.id for c in made), str(job.id), token


def _dry_call(
    action: str, agent_id: UUID, ids: list[UUID], job_id: str
) -> tuple[str, dict[str, Any]]:
    """The path and body of each call that takes `dry_run`."""
    chosen = {"check_ids": [str(i) for i in ids]}
    entries = {"checks": [{"name": f"c{n:04}", **PING} for n in range(len(ids))]}
    calls: dict[str, tuple[str, dict[str, Any]]] = {
        "enable": ("checks/bulk/enable", chosen),
        "disable": ("checks/bulk/disable", chosen),
        "delete": ("checks/bulk/delete", chosen),
        "modify": ("checks/bulk/modify", {**chosen, "interval_seconds": 90}),
        "replace": (
            f"agents/{agent_id}/checks/import",
            {**entries, "mode": "replace"},
        ),
        "create": (
            "checks/bulk/create",
            {
                "agent_id": str(agent_id),
                "items": [{"url": f"tcp://127.0.0.1:{n + 1}"} for n in range(len(ids))],
            },
        ),
        "template": (
            f"jobs/{job_id}/checks",
            {
                "agent_id": str(agent_id),
                "template": {"rules": [{"category": "host"}]},
            },
        ),
    }
    path, body = calls[action]
    return path, {**body, "dry_run": True}


async def _post(token: str, path: str, body: dict[str, Any]) -> Response:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
        timeout=300,
    ) as client:
        return await client.post(
            f"/api/v1/admin/{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )


@pytest.mark.parametrize("action", ["enable", "disable", "delete", "modify", "replace"])
async def test_a_held_check_makes_a_dry_run_busy(worker_db: Any, action: str) -> None:
    agent_id, ids, job, token = await _site(worker_db, 2)
    path, body = _dry_call(action, agent_id, ids, job)
    async with worker_db() as other:
        await other.execute(
            select(Check.id).where(Check.id == ids[1]).with_for_update()
        )
        busy = await _post(token, path, body)
    assert (busy.status_code, busy.json()["error"]) == (409, "CHECK_BUSY"), busy.text

    free = await _post(token, path, body)
    assert free.status_code == 200, free.text
    told = free.json()["data"]
    assert (told["success_count"], told["failure_count"]) == (2, 0)


async def _linked(maker: Any, ids: list[UUID]) -> None:
    """Have each check but the first depend on the first."""
    async with maker() as s:
        await s.execute(
            update(Check)
            .where(Check.id.in_(ids[1:]))
            .values(depends_on_check_id=ids[0])
        )
        await s.commit()


@pytest.mark.parametrize("held", ["row", "dependency"])
@pytest.mark.parametrize("action", ["enable", "disable", "delete", "modify", "replace"])
async def test_a_held_check_in_a_chain_makes_a_dry_run_busy(
    worker_db: Any, action: str, held: str
) -> None:
    """Whichever of its locks the other write holds, and none of its own is left."""
    agent_id, ids, job, token = await _site(worker_db, 3)
    await _linked(worker_db, ids)
    path, body = _dry_call(action, agent_id, ids, job)
    async with worker_db() as other:
        if held == "row":
            await other.execute(
                select(Check.id).where(Check.id == ids[1]).with_for_update()
            )
        else:
            assert await CheckDependencyCRUD.hold_dependency(other, [ids[1]])
        busy = await _post(token, path, body)
    assert (busy.status_code, busy.json()["error"]) == (409, "CHECK_BUSY"), busy.text

    async with worker_db() as s:
        assert await s.scalar(_DEPENDENCY_LOCKS) == 0
    free = await _post(token, path, body)
    assert free.status_code == 200, free.text
    told = free.json()["data"]
    assert (told["success_count"], told["failure_count"]) == (3, 0)


async def test_a_dry_run_whose_waits_together_pass_its_time_is_busy(
    worker_db: Any,
) -> None:
    """Each lock is given within a request's wait, 0.6 s here, and all of them are not."""
    _, ids, _, _ = await _site(worker_db, 2)
    await _linked(worker_db, ids)
    async with worker_db() as first, worker_db() as second, worker_db() as s:
        assert await CheckDependencyCRUD.hold_dependency(first, [ids[0]])
        assert await CheckDependencyCRUD.hold_dependency(second, [ids[1]])
        await s.execute(text("SET LOCAL statement_timeout = 1000"))

        async def modify() -> None:
            async with DryRunCRUD.undone(s):
                await CheckCoreService.bulk_modify(
                    s, ids, CheckUpdate(interval_seconds=90), actor_is_admin=True
                )

        running = asyncio.create_task(modify())
        await asyncio.sleep(0.45)
        await first.rollback()
        with pytest.raises(CheckBusyException):
            await running
        assert await s.scalar(select(1)) == 1
        await second.rollback()


@pytest.mark.parametrize("action", ["create", "replace", "template"])
async def test_a_held_agent_makes_a_dry_run_busy(worker_db: Any, action: str) -> None:
    agent_id, ids, job, token = await _site(worker_db, 1)
    path, body = _dry_call(action, agent_id, ids, job)
    async with worker_db() as other:
        await other.execute(
            select(Agent.id).where(Agent.id == agent_id).with_for_update()
        )
        busy = await _post(token, path, body)
    assert (busy.status_code, busy.json()["error"]) == (409, "CHECK_BUSY"), busy.text


@pytest.mark.parametrize("asked", ["pause", "revoke"])
@pytest.mark.parametrize(
    "action", ["modify", "delete", "replace", "create", "template"]
)
async def test_a_dry_run_of_a_thousand_keeps_nobody_out(
    worker_db: Any, action: str, asked: str
) -> None:
    """The agent reports, and an operator pauses it or revokes its key, while a dry run
    of a thousand of its checks goes on: each is answered, none with an error."""
    agent_id, ids, job, token = await _site(worker_db, 1000)
    path, body = _dry_call(action, agent_id, ids, job)
    running = asyncio.create_task(_post(token, path, body))

    async def reporting() -> None:
        while not running.done():
            async with worker_db() as s:
                at = utc_now()
                report = agent_report(
                    agent_id, *(check_result(i, at) for i in ids[:50]), ahead=None
                )
                try:
                    await send_report(s, report)
                except AuthorizationException:
                    return  # The operator paused it.
                await s.commit()
            await asyncio.sleep(0.05)

    async def operator() -> float:
        await asyncio.sleep(0.5)
        began = time.perf_counter()
        async with worker_db() as s:
            if asked == "pause":
                await AgentCoreService.pause_agent(s, agent_id)
            else:
                await AgentKeyCoreService.revoke_agent_key(s, agent_id)
            await s.commit()
        return time.perf_counter() - began

    reported, answered = await asyncio.gather(
        reporting(), operator(), return_exceptions=True
    )
    answer = await running
    # Told whole, ended for the operator, or ended for its time on a slow machine.
    assert answer.status_code in (200, 409, 422), answer.text
    assert not isinstance(answered, BaseException), answered
    assert reported is None
    # Past a request's own wait for a lock, 5 s, it would have been an error.
    assert answered < 5


async def test_a_dry_run_ends_within_a_requests_time(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, ids, job, token = await _site(worker_db, 2)
    path, body = _dry_call("replace", agent_id, ids, job)
    monkeypatch.setattr(dry_run_crud, "UNDONE_SECONDS", -1)
    monkeypatch.setattr(dry_run_crud, "LOOK_EVERY", 0)
    ended = await _post(token, path, body)
    assert ended.status_code == 422, ended.text
    assert "in parts" in ended.json()["message"]


async def test_making_many_checks_never_reads_the_agents_others(
    worker_db: Any,
) -> None:
    """Each check made reads as much whether the agent has few checks or many."""

    async def read_by(checks: int) -> int:
        agent_id, _, job, token = await _site(worker_db, checks)
        path, body = _dry_call("template", agent_id, [], job)
        body["template"]["hosts"] = [f"127.1.0.{n + 1}" for n in range(5)]
        loaded = 0

        def count(*_: Any) -> None:
            nonlocal loaded
            loaded += 1

        event.listen(Check, "load", count)
        try:
            made = await _post(token, path, body)
        finally:
            event.remove(Check, "load", count)
        assert made.json()["data"]["created"] == 5, made.text
        return loaded

    few, many = await read_by(5), await read_by(105)
    # The hundred more are read a few times to plan and to list, never once a check.
    assert many - few <= 400


async def test_a_write_that_connects_later_is_given_way_to(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostgreSQL shows a transaction the sessions there were at its first look."""
    monkeypatch.setattr(dry_run_crud, "LOOK_EVERY", 0)
    agent_id, _, _, _ = await _site(worker_db, 0)
    later = create_async_engine(get_engine().url, pool_size=1)
    held = select(Agent.id).where(Agent.id == agent_id)

    async def pause() -> None:
        async with later.begin() as connection:
            await connection.execute(held.with_for_update())

    async with worker_db() as s:
        with pytest.raises(CheckBusyException):
            async with DryRunCRUD.undone(s):
                await s.execute(held.with_for_update(read=True, key_share=True))
                await DryRunCRUD.give_way(s)
                waiting = asyncio.create_task(pause())
                async with asyncio.timeout(20):
                    while not waiting.done():
                        await asyncio.sleep(0.05)
                        await DryRunCRUD.give_way(s)
        await waiting
    await later.dispose()


async def test_a_dry_run_beside_a_real_import_on_another_agent(worker_db: Any) -> None:
    """What takes the lock of every import and bulk delete is told that it is busy, what
    takes none goes on, and the import is held up by neither."""
    theirs, _, _, _ = await _site(worker_db, 0)
    agent_id, ids, job, token = await _site(worker_db, 2)
    entries = [{"name": f"n{n}", **PING} for n in range(3)]
    async with worker_db() as real:
        made = await CheckTransferCoreService.bulk_import_checks(
            real, theirs, entries, overwrite=False, actor_is_admin=True
        )
        assert made["created"] == 3
        for action in ("replace", "delete"):
            busy = await _post(token, *_dry_call(action, agent_id, ids, job))
            assert busy.status_code == 409, busy.text
        for action in ("create", "modify", "disable"):
            free = await _post(token, *_dry_call(action, agent_id, ids, job))
            assert free.status_code == 200, free.text
            assert free.json()["data"]["success_count"] == 2
        await real.commit()

    async def importing() -> int:
        async with worker_db() as s:
            told = await CheckTransferCoreService.bulk_import_checks(
                s,
                theirs,
                [{**entry, "interval": 90} for entry in entries],
                overwrite=True,
                actor_is_admin=True,
            )
            await s.commit()
            return int(told["updated"])

    dry, updated = await asyncio.gather(
        _post(token, *_dry_call("replace", agent_id, ids, job)), importing()
    )
    assert updated == 3
    assert dry.status_code in (200, 409), dry.text
    async with worker_db() as s:
        rows = await s.scalars(select(Check).where(Check.agent_id == agent_id))
        assert {(c.id, c.interval_seconds == 90) for c in rows} == {
            (i, False) for i in ids
        }


@pytest.mark.parametrize("action", ["create", "replace", "modify"])
async def test_a_deadlock_in_one_entry_makes_a_dry_run_busy(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """It is the other write's doing, and no refusal of the check."""
    agent_id, ids, job, token = await _site(worker_db, 2)

    async def deadlock(*_: Any, **__: Any) -> None:
        raise DBAPIError("UPDATE", None, _Deadlock())

    monkeypatch.setattr(CheckCoreService, "create_check", deadlock)
    monkeypatch.setattr(CheckCoreService, "update_check", deadlock)
    busy = await _post(token, *_dry_call(action, agent_id, ids, job))
    assert (busy.status_code, busy.json()["error"]) == (409, "CHECK_BUSY"), busy.text
