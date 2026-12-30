"""Every writer of many checks looks their hosts' names up before it holds anything: a
name whose DNS is slow keeps no operator, report or other writer of the agent waiting."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.core import check_target_validator
from app.core.exceptions import ValidationException
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.admin_check_schema import AdminBulkCreate, AdminCheckImport
from app.schemas.admin_job_schema import AdminJobChecks
from app.services.core import check_lookup_core_service
from app.services.core.admin_job_core_service import AdminJobCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_bulk_run_core_service import CheckBulkRunCoreService
from app.services.core.check_dry_run_core_service import CheckDryRunCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.job_to_check_core_service import (
    JobToCheckCoreService,
    QuickCheckParams,
)
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SLOW = "slow.example"
_Write = Callable[[AsyncSession, UUID, UUID], Awaitable[Any]]


def _create(*, dry_run: bool) -> _Write:
    items = [{"url": f"tcp://{SLOW}:1"}, {"url": f"https://{SLOW}/a"}]

    async def write(db: AsyncSession, agent_id: UUID, _: UUID) -> Any:
        if dry_run:
            asked = AdminBulkCreate.model_validate(
                {"agent_id": agent_id, "items": items, "dry_run": True}
            )
            return await CheckDryRunCoreService.create(db, asked)
        params = {"agent_id": str(agent_id), "requests": items}
        return await CheckBulkRunCoreService.run_create(db, params)

    return write


def _import(entry: dict[str, Any], *, dry_run: bool, mode: str = "replace") -> _Write:
    entries = [{"name": "c", **entry}]

    async def write(db: AsyncSession, agent_id: UUID, _: UUID) -> Any:
        if dry_run:
            asked = AdminCheckImport.model_validate(
                {"mode": mode, "checks": entries, "dry_run": True}
            )
            return await CheckDryRunCoreService.import_checks(db, agent_id, asked)
        return await CheckTransferCoreService.bulk_import_checks(
            db, agent_id, entries, overwrite=mode == "replace", actor_is_admin=True
        )

    return write


def _from_scan(*, dry_run: bool) -> _Write:
    async def write(db: AsyncSession, agent_id: UUID, job_id: UUID) -> Any:
        asked = AdminJobChecks.model_validate(
            {"agent_id": agent_id, "kind": "ssh", "dry_run": dry_run}
        )
        return await AdminJobCoreService.create_checks(db, job_id, asked)

    return write


async def _quick(db: AsyncSession, agent_id: UUID, _: UUID) -> Any:
    params = QuickCheckParams(agent_id, "ping", SLOW, "quick", 60, 5, 0, [])
    return await JobToCheckCoreService.create_single_check(db, params)


ENTRIES: dict[str, dict[str, Any]] = {
    "target": {"check_type": "ping", "target": SLOW},
    "tcp": {"check_type": "tcp", "target": f"{SLOW}:22"},
    "connection string": {
        "check_type": "postgres",
        "target": "127.0.0.1",
        "connection_string": f"postgresql://u:p@{SLOW}/d",
        "query": "SELECT 1",
    },
    "database target": {
        "check_type": "mysql",
        "target": f"mysql://u:p@{SLOW}/d",
        "query": "SELECT 1",
    },
    "connect_to": {
        "check_type": "http",
        "target": "https://127.0.0.1/",
        "connect_to": f"{SLOW}:443",
    },
}
WRITES: dict[str, _Write] = {
    "dry create": _create(dry_run=True),
    "create": _create(dry_run=False),
    "dry kind": _from_scan(dry_run=True),
    "kind": _from_scan(dry_run=False),
    "quick": _quick,
    **{
        f"{'dry ' if dry else ''}import {what}": _import(entry, dry_run=dry)
        for what, entry in ENTRIES.items()
        for dry in (True, False)
    },
    "import new": _import(
        {"check_type": "ping", "target": SLOW, "name": "new"}, dry_run=True
    ),
}


async def _site(maker: Any) -> tuple[UUID, UUID]:
    """An agent with a check `c`, and a scan that found a host of a slow name."""
    async with maker() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        s.add(
            make_check(
                agent_id=agent.id,
                display_name="c",
                check_type="ping",
                target="127.0.0.1",
            )
        )
        job = Job(
            job_type=JobType.NETWORK_SCAN,
            agent_id=agent.id,
            status=JobStatus.COMPLETED,
            params={},
            result={
                "discovered_hosts": [
                    {"ip": "10.0.0.8", "hostname": SLOW, "open_ports": [22]}
                ]
            },
        )
        s.add(job)
        await s.commit()
        return agent.id, job.id


class _SlowNames:
    """Each look-up of SLOW waits until it is let go."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked, self.answer = threading.Event(), threading.Event()
        self.count = 0
        real = check_target_validator.assert_target_allowed

        def judged(target: str, **kwargs: Any) -> None:
            if SLOW not in target:
                real(target, **kwargs)
                return
            self.count += 1
            self.asked.set()
            self.answer.wait(40)

        monkeypatch.setattr(check_target_validator, "assert_target_allowed", judged)


@pytest.mark.parametrize("what", WRITES)
async def test_an_operator_pauses_the_agent_while_a_name_is_looked_up(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    agent_id, job_id = await _site(worker_db)
    names = _SlowNames(monkeypatch)

    async def write() -> Any:
        async with worker_db() as s:
            told = await WRITES[what](s, agent_id, job_id)
            await s.commit()
            return told

    writing = asyncio.create_task(write())
    try:
        assert await asyncio.to_thread(names.asked.wait, 20)
        async with worker_db() as s:
            await AgentCoreService.pause_agent(s, agent_id)
            await s.commit()
        asked = names.count
    finally:
        names.answer.set()
        await writing
    # None is looked up again once locks are held.
    assert names.count == max(asked, 2 if what.endswith("create") else 1)


@pytest.mark.parametrize("what", ["dry create", "dry import target", "dry kind"])
async def test_a_request_waits_for_names_only_so_long(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    agent_id, job_id = await _site(worker_db)
    names = _SlowNames(monkeypatch)
    monkeypatch.setattr(check_lookup_core_service, "LOOKUPS_SECONDS", 0.3)
    try:
        async with worker_db() as s:
            with pytest.raises(ValidationException, match="too long to look up"):
                await WRITES[what](s, agent_id, job_id)
    finally:
        names.answer.set()


@pytest.mark.parametrize("what", ["dry create", "create", "dry import target"])
async def test_a_name_that_leads_where_no_check_may_is_still_refused(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    agent_id, job_id = await _site(worker_db)
    real = check_target_validator.assert_target_allowed

    def led(target: str, **kwargs: Any) -> None:
        real("169.254.169.254" if SLOW in target else target, **kwargs)

    monkeypatch.setattr(check_target_validator, "assert_target_allowed", led)
    async with worker_db() as s:
        told = await WRITES[what](s, agent_id, job_id)
    assert "169.254.169.254" in str(told)
    refused = told["failure_count"] if isinstance(told, dict) else told.failure_count
    assert refused == (2 if "create" in what else 1)


async def test_an_import_judges_the_check_as_it_is_once_the_names_are_known(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The names are looked up for the checks as they were; what is written is judged,
    and changed, on the checks as they are."""
    agent_id, job_id = await _site(worker_db)
    names = _SlowNames(monkeypatch)
    entry = {"check_type": "ping", "target": SLOW}
    write = _import(entry, dry_run=False, mode="merge")

    async def run() -> Any:
        async with worker_db() as s:
            told = await write(s, agent_id, job_id)
            await s.commit()
            return told

    async with worker_db() as s:
        (check,) = await s.scalars(select(Check).where(Check.agent_id == agent_id))
        check.display_name = "before"
        await s.commit()
        check_id = check.id
    running = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(names.asked.wait, 20)
        async with worker_db() as s:
            held = await s.get(Check, check_id)
            assert held is not None
            held.display_name = "c"
            await s.commit()
    finally:
        names.answer.set()
    told = await running
    assert (told["created"], told["skipped"], told["errors"]) == (0, 1, [])


async def test_slow_names_given_up_on_hold_up_no_other_call(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look-up cannot be stopped, so each call has threads of its own."""
    agent_id, _ = await _site(worker_db)
    names = _SlowNames(monkeypatch)
    items = [{"url": f"tcp://{SLOW}:{n + 1}"} for n in range(64)]
    asked = {"agent_id": agent_id, "dry_run": True}
    monkeypatch.setattr(check_lookup_core_service, "LOOKUPS_SECONDS", 0.5)
    try:
        async with worker_db() as s:
            with pytest.raises(ValidationException, match="too long to look up"):
                await CheckDryRunCoreService.create(
                    s, AdminBulkCreate.model_validate({**asked, "items": items})
                )
        monkeypatch.setattr(check_lookup_core_service, "LOOKUPS_SECONDS", 15)
        async with worker_db() as s:
            quick = {**asked, "items": [{"url": "tcp://127.0.0.1:1"}]}
            told = await CheckDryRunCoreService.create(
                s, AdminBulkCreate.model_validate(quick)
            )
        assert told.success_count == 1
    finally:
        names.answer.set()
