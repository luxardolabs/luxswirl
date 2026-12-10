"""The edges of a maintenance job cancel.

1. Only a cancel leaves a job failed, "Cancelled before it ran", started_at NULL:
   a job the worker failed with that very text, or one a restart interrupted,
   is still refused as started.
2. A repeated cancel judges who may cancel first: another editor, a viewer, a
   demoted owner and an admin's "Read and write" token get 403, by the API and
   by MCP, on a job already cancelled.
3. A cancel racing the pruning of failed jobs is a 404, never a 500.
4. Two cancels at once both answer the cancelled job.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_worker import HANDLERS, JobFailed, process_next_job
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import MaintenanceJobStartedException, NotFoundException
from app.core.rate_limit import limiter
from app.crud.maintenance_job_crud import MaintenanceJobCRUD
from app.main import app
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.maintenance_job_core_service import (
    CANCELLED_ERROR,
    MaintenanceJobCoreService,
)
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from mcp_server.test_mcp_wire import _call, _headers, _result, wire_client
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

JOBS = "/api/v1/admin/maintenance-jobs"


async def _user(db: AsyncSession, role: str) -> User:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    return user


async def _job(
    db: AsyncSession,
    owner_id: UUID | None,
    status: MaintenanceJobStatus = MaintenanceJobStatus.QUEUED,
) -> UUID:
    job = MaintenanceJob(
        id=uuid4(),
        kind=MaintenanceJobKind.BULK_CHECK_DELETE,
        target_id=uuid4(),
        params={"check_ids": []},
        status=status,
        owner_id=owner_id,
    )
    db.add(job)
    await db.flush()
    return job.id


async def _token(db: AsyncSession, user: User, scopes: list[str]) -> str:
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="r3", scopes=scopes)
    )
    return plaintext


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


# ── 1. Only a cancel reads as cancelled ──────────────────────────────────────


async def test_a_job_the_worker_failed_with_the_cancel_text_is_still_started(
    worker_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler failing with exactly CANCELLED_ERROR: started_at is set, so 409."""

    async def handler(db: AsyncSession, job: MaintenanceJob) -> None:
        raise JobFailed(CANCELLED_ERROR)

    monkeypatch.setitem(HANDLERS, MaintenanceJobKind.BULK_CHECK_DELETE, handler)
    async with worker_db() as s:
        owner = make_user(role="editor")
        s.add(owner)
        await s.flush()
        owner_id = owner.id
        job_id = await _job(s, owner_id)
        await s.commit()

    assert await process_next_job() is True
    async with worker_db() as s:
        stored = await s.scalar(
            select(MaintenanceJob).where(MaintenanceJob.id == job_id)
        )
        assert stored is not None
        assert (stored.status, stored.error) == ("failed", CANCELLED_ERROR)
        assert stored.started_at is not None
        with pytest.raises(MaintenanceJobStartedException):
            await MaintenanceJobCoreService.cancel(
                s, job_id, owner_id, actor_is_admin=False
            )


async def test_a_job_a_restart_interrupted_is_still_started(db: AsyncSession) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id, MaintenanceJobStatus.RUNNING)
    await db.execute(
        update(MaintenanceJob)
        .where(MaintenanceJob.id == job_id)
        .values(started_at=utc_now())
    )
    assert await MaintenanceJobCoreService.mark_interrupted_on_restart(db) >= 1

    with pytest.raises(MaintenanceJobStartedException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, owner.id, actor_is_admin=False
        )


# ── 2. A repeated cancel is judged as the first ──────────────────────────────


async def _cancelled_job(db: AsyncSession) -> tuple[User, UUID]:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    await MaintenanceJobCoreService.cancel(db, job_id, owner.id, actor_is_admin=False)
    return owner, job_id


@pytest.mark.parametrize(
    ("role", "scopes"),
    [
        ("editor", ["*"]),
        ("admin", ["*:read", "*:write"]),
    ],
)
async def test_the_api_refuses_a_repeat_cancel_by_one_who_may_not_cancel(
    db: AsyncSession, client: AsyncClient, role: str, scopes: list[str]
) -> None:
    _, job_id = await _cancelled_job(db)
    token = await _token(db, await _user(db, role), scopes)

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers={"Authorization": f"Bearer {token}"}
    )

    assert resp.status_code == 403, resp.text


async def test_the_api_refuses_a_repeat_cancel_by_a_demoted_owner(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner, job_id = await _cancelled_job(db)
    token = await _token(db, owner, ["*"])
    owner.role = "viewer"
    await db.flush()

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers={"Authorization": f"Bearer {token}"}
    )

    assert resp.status_code == 403, resp.text


async def test_control_the_owner_and_an_admin_repeat_a_cancel(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner, job_id = await _cancelled_job(db)
    for user in (owner, await _user(db, "admin")):
        token = await _token(db, user, ["*"])
        resp = await client.post(
            f"{JOBS}/{job_id}/cancel", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 200, resp.text
        body = api_body(resp)
        assert (body["status"], body["error"]) == ("failed", CANCELLED_ERROR)


@pytest.mark.parametrize(
    ("role", "scopes"),
    [("editor", ["*"]), ("admin", ["*:read", "*:write"])],
)
async def test_mcp_refuses_a_repeat_cancel_by_one_who_may_not_cancel(
    db: AsyncSession, role: str, scopes: list[str]
) -> None:
    _, job_id = await _cancelled_job(db)
    token = await _token(db, await _user(db, role), scopes)

    async with wire_client() as mcp:
        response = await mcp.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("cancel_maintenance_job", {"job_id": str(job_id)}),
        )

    result = _result(response)
    assert result["isError"] is True, result
    assert "owner or an admin" in result["content"][0]["text"]


# ── 3. Pruning ───────────────────────────────────────────────────────────────


async def test_a_cancel_racing_the_prune_is_not_found(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job is read, then pruned before the update: 404."""
    owner, job_id = await _cancelled_job(db)
    original = MaintenanceJobCRUD.cancel_queued

    async def pruned_first(session: AsyncSession, jid: UUID, error: str) -> bool:
        await MaintenanceJobCRUD.delete_old_terminal(
            session, utc_now().replace(year=3000)
        )
        return await original(session, jid, error)

    monkeypatch.setattr(MaintenanceJobCRUD, "cancel_queued", staticmethod(pruned_first))

    with pytest.raises(NotFoundException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, owner.id, actor_is_admin=False
        )


async def test_the_api_answers_a_pruned_job_404(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner, job_id = await _cancelled_job(db)
    token = await _token(db, owner, ["*"])
    await MaintenanceJobCRUD.delete_old_terminal(db, utc_now().replace(year=3000))

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers={"Authorization": f"Bearer {token}"}
    )

    assert resp.status_code == 404, resp.text


# ── 4. Two cancels at once ───────────────────────────────────────────────────


async def test_two_cancels_at_once_both_answer_the_cancelled_job(worker_db) -> None:
    async with worker_db() as s:
        owner = make_user(role="editor")
        admin = make_user(role="admin")
        s.add_all([owner, admin])
        await s.flush()
        owner_id, admin_id = owner.id, admin.id
        job_id = await _job(s, owner_id)
        await s.commit()

    async def cancel(actor: UUID, is_admin: bool) -> str:
        async with worker_db() as s:
            job = await MaintenanceJobCoreService.cancel(
                s, job_id, actor, actor_is_admin=is_admin
            )
            await asyncio.sleep(0.2)
            await s.commit()
            return str(job.status)

    results = await asyncio.gather(cancel(owner_id, False), cancel(admin_id, True))
    assert results == ["failed", "failed"]
