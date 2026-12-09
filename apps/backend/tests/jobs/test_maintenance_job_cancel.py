"""A maintenance job is cancelled only while it is queued.

A cancelled job is `failed` with the error "Cancelled before it ran": API v1's
statuses hold it, with no new one.

A running job commits its entries in savepoints, so stopping one would leave it
half applied: only a queued job is cancelled, and a running or finished one is
refused with 409. The cancel is one conditional update (`WHERE status =
'queued'`), so it and the worker's claim (FOR UPDATE SKIP LOCKED) never both
win. The job's owner cancels it, or an admin; another editor is refused.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_worker import HANDLERS, process_next_job
from app.core.config import settings
from app.core.exceptions import (
    AuthorizationException,
    MaintenanceJobStartedException,
    NotFoundException,
)
from app.core.rate_limit import limiter
from app.main import app
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.maintenance_job_core_service import (
    CANCELLED_ERROR,
    MaintenanceJobCoreService,
)
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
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


async def _assert_cancelled(db: AsyncSession, job_id: UUID) -> None:
    db.expire_all()
    stored = await db.scalar(select(MaintenanceJob).where(MaintenanceJob.id == job_id))
    assert stored is not None
    assert (stored.status, stored.error) == (
        MaintenanceJobStatus.FAILED,
        CANCELLED_ERROR,
    )
    assert stored.completed_at is not None


async def _status(db: AsyncSession, job_id: UUID) -> MaintenanceJobStatus:
    db.expire_all()
    status = await db.scalar(
        select(MaintenanceJob.status).where(MaintenanceJob.id == job_id)
    )
    assert status is not None
    return status


# ── Core ─────────────────────────────────────────────────────────────────────


async def test_the_owner_cancels_a_queued_job(db: AsyncSession) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)

    job = await MaintenanceJobCoreService.cancel(db, job_id, owner.id)

    assert CANCELLED_ERROR == "Cancelled before it ran"
    assert (job.status, job.error) == (MaintenanceJobStatus.FAILED, CANCELLED_ERROR)
    await _assert_cancelled(db, job_id)


@pytest.mark.parametrize(
    "status",
    [
        MaintenanceJobStatus.RUNNING,
        MaintenanceJobStatus.DONE,
        MaintenanceJobStatus.FAILED,
    ],
)
async def test_a_job_no_longer_queued_is_refused(
    db: AsyncSession, status: MaintenanceJobStatus
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id, status)

    with pytest.raises(MaintenanceJobStartedException) as refused:
        await MaintenanceJobCoreService.cancel(db, job_id, owner.id)

    assert refused.value.status_code == 409
    assert await _status(db, job_id) == status


async def test_another_editor_is_refused_and_an_admin_is_not(db: AsyncSession) -> None:
    owner_id = (await _user(db, "editor")).id
    other_id = (await _user(db, "editor")).id
    admin_id = (await _user(db, "admin")).id
    job_id = await _job(db, owner_id)

    with pytest.raises(AuthorizationException):
        await MaintenanceJobCoreService.cancel(db, job_id, other_id)
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED

    job = await MaintenanceJobCoreService.cancel(db, job_id, admin_id)
    assert (job.status, job.error) == (MaintenanceJobStatus.FAILED, CANCELLED_ERROR)


async def test_an_owner_no_longer_an_active_editor_is_refused(
    db: AsyncSession,
) -> None:
    owner_ids = [(await _user(db, "viewer")).id, (await _inactive_editor(db)).id]
    for owner_id in owner_ids:
        job_id = await _job(db, owner_id)
        with pytest.raises(AuthorizationException):
            await MaintenanceJobCoreService.cancel(db, job_id, owner_id)
        assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def _inactive_editor(db: AsyncSession) -> User:
    user = make_user(role="editor", is_active=False)
    db.add(user)
    await db.flush()
    return user


async def test_an_unknown_job_is_not_found(db: AsyncSession) -> None:
    admin = await _user(db, "admin")
    with pytest.raises(NotFoundException):
        await MaintenanceJobCoreService.cancel(db, uuid4(), admin.id)


# ── Against the worker (really committed) ────────────────────────────────────


async def _seed(worker_db, *, owner_role: str = "editor") -> tuple[UUID, UUID]:
    async with worker_db() as s:
        owner = make_user(role=owner_role)
        owner_id = owner.id
        s.add(owner)
        await s.flush()
        job_id = await _job(s, owner_id)
        await s.commit()
    return owner_id, job_id


def _record_runs(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    ran: list[UUID] = []

    async def handler(db: AsyncSession, job: MaintenanceJob) -> None:
        ran.append(job.id)

    monkeypatch.setitem(HANDLERS, MaintenanceJobKind.BULK_CHECK_DELETE, handler)
    return ran


async def test_a_cancelled_job_is_never_run(
    worker_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = _record_runs(monkeypatch)
    owner_id, job_id = await _seed(worker_db)

    async with worker_db() as s:
        await MaintenanceJobCoreService.cancel(s, job_id, owner_id)
        await s.commit()

    assert await process_next_job() is False
    assert ran == []
    async with worker_db() as s:
        await _assert_cancelled(s, job_id)


async def test_a_cancel_behind_the_claim_loses(
    worker_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim holds the row: the cancel waits for it, then finds it running."""
    owner_id, job_id = await _seed(worker_db)

    async with worker_db() as claim:
        assert await MaintenanceJobCoreService.claim_next(claim) == job_id

        async def cancel() -> None:
            async with worker_db() as s:
                await MaintenanceJobCoreService.cancel(s, job_id, owner_id)
                await s.commit()

        cancelling = asyncio.create_task(cancel())
        await asyncio.sleep(0.5)
        assert not cancelling.done(), "the cancel did not wait for the claim's lock"

        await MaintenanceJobCoreService.mark_running(claim, job_id)
        await claim.commit()

    with pytest.raises(MaintenanceJobStartedException):
        await cancelling
    async with worker_db() as s:
        assert await _status(s, job_id) == MaintenanceJobStatus.RUNNING


async def test_a_claim_behind_the_cancel_skips_the_job(
    worker_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel holds the row: the claim skips it, and never finds it queued again."""
    ran = _record_runs(monkeypatch)
    owner_id, job_id = await _seed(worker_db)

    async with worker_db() as cancel:
        await MaintenanceJobCoreService.cancel(cancel, job_id, owner_id)
        assert await process_next_job() is False
        await cancel.commit()

    assert await process_next_job() is False
    assert ran == []
    async with worker_db() as s:
        await _assert_cancelled(s, job_id)


async def test_a_cancel_racing_the_worker_has_exactly_one_winner(
    worker_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(10):
        ran = _record_runs(monkeypatch)
        owner_id, job_id = await _seed(worker_db)

        async def cancel(owner_id: UUID = owner_id, job_id: UUID = job_id) -> bool:
            async with worker_db() as s:
                try:
                    await MaintenanceJobCoreService.cancel(s, job_id, owner_id)
                except MaintenanceJobStartedException:
                    return False
                await s.commit()
                return True

        cancelled, claimed = await asyncio.gather(cancel(), process_next_job())

        assert cancelled is not claimed
        assert (ran == [job_id]) is claimed
        async with worker_db() as s:
            if claimed:
                assert await _status(s, job_id) == MaintenanceJobStatus.DONE
            else:
                await _assert_cancelled(s, job_id)


# ── Admin API ────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _token(db: AsyncSession, user: User, scopes: list[str]) -> dict[str, str]:
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=scopes)
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def test_the_api_cancels_a_queued_job_for_its_owner(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, owner, ["*"])
    )

    assert resp.status_code == 200, resp.text
    body = api_body(resp)
    assert (body["status"], body["error"]) == ("failed", CANCELLED_ERROR)
    await _assert_cancelled(db, job_id)


async def test_the_api_refuses_a_running_job_with_409(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id, MaintenanceJobStatus.RUNNING)

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, owner, ["*"])
    )

    assert resp.status_code == 409, resp.text
    assert api_body(resp)["error"] == "JOB_STARTED"
    assert await _status(db, job_id) == MaintenanceJobStatus.RUNNING


async def test_the_api_refuses_another_editor_and_allows_an_admin(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)

    other = await _token(db, await _user(db, "editor"), ["*"])
    resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=other)
    assert resp.status_code == 403, resp.text
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED

    admin = await _token(db, await _user(db, "admin"), ["*"])
    resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=admin)
    assert resp.status_code == 200, resp.text
    body = api_body(resp)
    assert (body["status"], body["error"]) == ("failed", CANCELLED_ERROR)


@pytest.mark.parametrize(
    ("role", "scopes"),
    [("viewer", ["*"]), ("editor", ["*:read"]), ("editor", ["checks:*"])],
)
async def test_the_api_cancel_needs_an_editor_with_jobs_write(
    db: AsyncSession, client: AsyncClient, role: str, scopes: list[str]
) -> None:
    owner = await _user(db, role)
    job_id = await _job(db, owner.id)

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, owner, scopes)
    )

    assert resp.status_code == 403, resp.text
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_the_api_cancel_of_an_unknown_job_is_404(
    db: AsyncSession, client: AsyncClient
) -> None:
    admin = await _token(db, await _user(db, "admin"), ["*"])
    resp = await client.post(f"{JOBS}/{uuid4()}/cancel", headers=admin)
    assert resp.status_code == 404, resp.text


# ── Web ──────────────────────────────────────────────────────────────────────


async def _web(db: AsyncSession, user: User) -> AsyncClient:
    _, token = await AuthCoreService().create_session(db, user.id)
    c = AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    )
    c.cookies.set(settings.security.session_cookie_name, token)
    return c


async def test_the_status_partial_offers_a_cancel_to_the_owner_alone(
    db: AsyncSession,
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    cancel_url = f"/maintenance/{job_id}/cancel"

    async with await _web(db, owner) as c:
        resp = await c.get(
            f"/maintenance/{job_id}/status", headers={"HX-Request": "true"}
        )
    assert resp.status_code == 200, resp.text
    assert cancel_url in resp.text

    async with await _web(db, await _user(db, "editor")) as c:
        resp = await c.get(
            f"/maintenance/{job_id}/status", headers={"HX-Request": "true"}
        )
    assert resp.status_code == 200, resp.text
    assert cancel_url not in resp.text


async def test_the_web_cancel_leaves_the_job_failed_as_cancelled(
    db: AsyncSession,
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)

    async with await _web(db, owner) as c:
        resp = await c.post(
            f"/maintenance/{job_id}/cancel", headers={"HX-Request": "true"}
        )

    assert resp.status_code == 200, resp.text
    assert CANCELLED_ERROR in resp.text
    assert "hx-trigger" not in resp.text, "a cancelled job is terminal"
    assert f"/maintenance/{job_id}/cancel" not in resp.text
    await _assert_cancelled(db, job_id)


async def test_the_web_refuses_a_running_job_and_another_editor(
    db: AsyncSession,
) -> None:
    owner = await _user(db, "editor")
    running = await _job(db, owner.id, MaintenanceJobStatus.RUNNING)
    queued = await _job(db, owner.id)

    async with await _web(db, owner) as c:
        resp = await c.post(
            f"/maintenance/{running}/cancel", headers={"HX-Request": "true"}
        )
    assert resp.status_code == 409, resp.text
    assert await _status(db, running) == MaintenanceJobStatus.RUNNING

    async with await _web(db, await _user(db, "editor")) as c:
        resp = await c.post(
            f"/maintenance/{queued}/cancel", headers={"HX-Request": "true"}
        )
    assert resp.status_code == 403, resp.text
    assert await _status(db, queued) == MaintenanceJobStatus.QUEUED
