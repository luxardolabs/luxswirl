"""A maintenance request or cancel sent again.

A cancel sent again (a retry whose answer was lost, a double-click, two admins
at once) answers the cancelled job again: it never ran, so it is never
reported as started; a running job is still refused. An agent delete sent again
by its owner is their job with the same rights and a 409 with other rights;
only the wrong-key error of reading those rights becomes a 409, never a lost
connection.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import (
    DuplicateResourceException,
    MaintenanceJobStartedException,
)
from app.core.rate_limit import limiter
from app.crud.maintenance_job_crud import MaintenanceJobCRUD
from app.main import app
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.maintenance_job_core_service import (
    CANCELLED_ERROR,
    MaintenanceJobCoreService,
)
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

JOBS = "/api/v1/admin/maintenance-jobs"


async def _user(db: AsyncSession, role: str) -> User:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    return user


async def _job(db: AsyncSession, owner_id: UUID) -> UUID:
    job = MaintenanceJob(
        id=uuid4(),
        kind=MaintenanceJobKind.BULK_CHECK_DELETE,
        target_id=uuid4(),
        params={"check_ids": []},
        status=MaintenanceJobStatus.QUEUED,
        owner_id=owner_id,
    )
    db.add(job)
    await db.flush()
    return job.id


async def _agent_delete(
    db: AsyncSession, target: UUID, owner_id: UUID, *, actor_is_admin: bool
) -> MaintenanceJobResponse:
    return await MaintenanceJobCoreService.enqueue(
        db,
        kind=MaintenanceJobKind.AGENT_DELETE,
        target_id=target,
        owner_id=owner_id,
        actor_is_admin=actor_is_admin,
    )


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


# ── A cancel sent again ──────────────────────────────────────────────────────


async def test_a_second_cancel_answers_the_cancelled_job(
    db: AsyncSession,
) -> None:
    """A double click, or a client retrying a cancel whose answer was lost, is
    answered the cancelled job, never "has already started": it never ran."""
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    await MaintenanceJobCoreService.cancel(db, job_id, owner.id, actor_is_admin=False)

    stored = await db.scalar(select(MaintenanceJob).where(MaintenanceJob.id == job_id))
    assert stored is not None
    assert stored.started_at is None  # it never ran

    again = await MaintenanceJobCoreService.cancel(
        db, job_id, owner.id, actor_is_admin=False
    )
    assert (again.status, again.error) == (MaintenanceJobStatus.FAILED, CANCELLED_ERROR)


async def test_the_api_retry_of_a_cancel_answers_the_cancelled_job(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    headers = await _token(db, owner, ["*"])

    first = await client.post(f"{JOBS}/{job_id}/cancel", headers=headers)
    assert first.status_code == 200, first.text

    retry = await client.post(f"{JOBS}/{job_id}/cancel", headers=headers)
    assert retry.status_code == 200, retry.text
    assert api_body(retry) == api_body(first)


# ── What a repeat never changes ──────────────────────────────────────────────


async def test_a_running_job_is_still_refused_as_started(db: AsyncSession) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    await MaintenanceJobCRUD.mark_running(db, job_id)
    with pytest.raises(MaintenanceJobStartedException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, owner.id, actor_is_admin=False
        )


async def test_a_lost_connection_reading_an_agent_deletes_rights_is_not_a_409(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the field-encryption DatabaseException becomes the wrong-key 409;
    a driver error (lost connection, timeout) is SQLAlchemy's, and propagates."""
    admin = await _user(db, "admin")
    target = uuid4()
    await _agent_delete(db, target, admin.id, actor_is_admin=False)

    async def lost(_db: AsyncSession, _job_id: UUID) -> None:
        raise OperationalError("SELECT", {}, ConnectionError("connection lost"))

    monkeypatch.setattr(MaintenanceJobCRUD, "get_params", lost)
    with pytest.raises(OperationalError):
        await _agent_delete(db, target, admin.id, actor_is_admin=False)


async def test_an_agent_delete_repeated_with_the_same_rights_is_the_same_job(
    db: AsyncSession,
) -> None:
    admin = await _user(db, "admin")
    target = uuid4()
    first = await _agent_delete(db, target, admin.id, actor_is_admin=True)
    again = await _agent_delete(db, target, admin.id, actor_is_admin=True)
    assert again.id == first.id


async def test_an_agent_delete_repeated_with_other_rights_is_409(
    db: AsyncSession,
) -> None:
    admin = await _user(db, "admin")
    target = uuid4()
    await _agent_delete(db, target, admin.id, actor_is_admin=False)
    with pytest.raises(DuplicateResourceException):
        await _agent_delete(db, target, admin.id, actor_is_admin=True)


async def test_a_cancel_answers_the_stored_state_in_one_session(
    db: AsyncSession,
) -> None:
    """populate_existing: the re-read answers what the UPDATE wrote, not the
    first read's queued copy; a later GET in the same session agrees."""
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    before = await MaintenanceJobCRUD.get_by_id(db, job_id)
    assert before is not None and before.status == MaintenanceJobStatus.QUEUED

    answered = await MaintenanceJobCoreService.cancel(
        db, job_id, owner.id, actor_is_admin=False
    )
    polled = await MaintenanceJobCoreService.get_by_id(db, job_id)
    assert answered.status == polled.status == MaintenanceJobStatus.FAILED
    assert answered.error == polled.error == CANCELLED_ERROR


async def test_two_admins_cancelling_at_once_are_both_answered_the_cancelled_job(
    db: AsyncSession,
) -> None:
    owner = await _user(db, "editor")
    first_admin = await _user(db, "admin")
    second_admin = await _user(db, "admin")
    job_id = await _job(db, owner.id)

    answers = [
        await MaintenanceJobCoreService.cancel(
            db, job_id, admin.id, actor_is_admin=True
        )
        for admin in (first_admin, second_admin)
    ]

    assert answers[0] == answers[1]
    assert (answers[1].status, answers[1].error) == (
        MaintenanceJobStatus.FAILED,
        CANCELLED_ERROR,
    )


async def test_a_job_that_failed_on_its_own_is_still_refused_as_started(
    db: AsyncSession,
) -> None:
    """Only a cancelled job, one that never ran, is answered again."""
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    await MaintenanceJobCRUD.mark_running(db, job_id)
    await MaintenanceJobCRUD.mark_failed(db, job_id, CANCELLED_ERROR)

    with pytest.raises(MaintenanceJobStartedException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, owner.id, actor_is_admin=False
        )
