"""A queued maintenance job whose params the configured key cannot read.

Such a job stops the queue (test_maintenance_job_unreadable_params.py), and
cancelling it is how an admin frees the queue after a key rotation: the cancel
never reads its params, so it succeeds under any key. A repeat of the same
owner's agent delete, which compares the rights the job was queued with, is
answered 409 for such a job rather than a 500.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import DuplicateResourceException
from app.core.rate_limit import limiter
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
from cryptography.fernet import Fernet
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

pytestmark = pytest.mark.integration

JOBS = "/api/v1/admin/maintenance-jobs"


async def _seed(worker_db: Any) -> tuple[UUID, UUID]:
    """A committed admin and a committed queued job owned by an editor."""
    async with worker_db() as s:
        owner = make_user(role="editor")
        admin = make_user(role="admin")
        s.add_all([owner, admin])
        await s.flush()
        job = MaintenanceJob(
            id=uuid4(),
            kind=MaintenanceJobKind.BULK_CHECK_DELETE,
            target_id=None,
            owner_id=owner.id,
            status=MaintenanceJobStatus.QUEUED,
            params={"check_ids": []},
        )
        s.add(job)
        await s.commit()
        return job.id, admin.id


async def _stored(worker_db: Any, job_id: UUID) -> tuple[Any, Any]:
    async with worker_db() as s:
        row = (
            await s.execute(
                select(MaintenanceJob.status, MaintenanceJob.error).where(
                    MaintenanceJob.id == job_id
                )
            )
        ).one()
        return row[0], row[1]


async def test_an_admin_cancels_a_queued_job_under_the_right_key(
    worker_db: Any,
) -> None:
    job_id, admin_id = await _seed(worker_db)
    async with worker_db() as s:
        job = await MaintenanceJobCoreService.cancel(
            s, job_id, admin_id, actor_is_admin=True
        )
        await s.commit()
    assert job.error == CANCELLED_ERROR
    assert await _stored(worker_db, job_id) == (
        MaintenanceJobStatus.FAILED,
        CANCELLED_ERROR,
    )


async def test_a_job_whose_params_do_not_decrypt_still_polls(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, _ = await _seed(worker_db)
    monkeypatch.setattr(
        settings.security, "field_encryption_key", Fernet.generate_key().decode()
    )
    async with worker_db() as s:
        job = await MaintenanceJobCoreService.get_by_id(s, job_id)
    assert job.status == MaintenanceJobStatus.QUEUED


async def test_an_admin_cancels_a_job_whose_params_do_not_decrypt(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job that stops the queue is the one an admin most needs to cancel."""
    job_id, admin_id = await _seed(worker_db)
    monkeypatch.setattr(
        settings.security, "field_encryption_key", Fernet.generate_key().decode()
    )
    async with worker_db() as s:
        job = await MaintenanceJobCoreService.cancel(
            s, job_id, admin_id, actor_is_admin=True
        )
        await s.commit()
    assert (job.status, job.error) == (MaintenanceJobStatus.FAILED, CANCELLED_ERROR)
    assert await _stored(worker_db, job_id) == (
        MaintenanceJobStatus.FAILED,
        CANCELLED_ERROR,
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


async def test_the_api_cancels_a_job_whose_params_do_not_decrypt(
    worker_db: Any, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, admin_id = await _seed(worker_db)
    async with worker_db() as s:
        admin = await s.get(User, admin_id)
        assert admin is not None
        _, token = await ApiTokenCoreService.create_token(
            s, admin.id, ApiTokenCreate(name="t", scopes=["*"])
        )
        await s.commit()
    monkeypatch.setattr(
        settings.security, "field_encryption_key", Fernet.generate_key().decode()
    )
    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200, resp.text
    assert api_body(resp)["error"] == CANCELLED_ERROR


async def test_any_token_reads_a_jobs_owner_id(
    worker_db: Any, client: AsyncClient
) -> None:
    """A viewer's token reads the owner's id too, as it reads any job."""
    job_id, _ = await _seed(worker_db)
    async with worker_db() as s:
        viewer = make_user(role="viewer")
        s.add(viewer)
        await s.flush()
        _, token = await ApiTokenCoreService.create_token(
            s, viewer.id, ApiTokenCreate(name="t", scopes=["*"])
        )
        await s.commit()
    resp = await client.get(
        f"{JOBS}/{job_id}", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200, resp.text
    assert api_body(resp)["owner_id"] is not None


async def test_a_repeat_of_an_agent_delete_whose_job_does_not_decrypt_is_409(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same owner's repeat compares the rights its job was queued with,
    which sit in the params: unreadable, the repeat is refused, never a 500."""
    target = uuid4()
    async with worker_db() as s:
        admin = make_user(role="admin")
        s.add(admin)
        await s.flush()
        admin_id = admin.id
        first = await MaintenanceJobCoreService.enqueue(
            s,
            kind=MaintenanceJobKind.AGENT_DELETE,
            target_id=target,
            owner_id=admin_id,
            actor_is_admin=True,
        )
        await s.commit()
    monkeypatch.setattr(
        settings.security, "field_encryption_key", Fernet.generate_key().decode()
    )

    async with worker_db() as s:
        with pytest.raises(DuplicateResourceException) as refused:
            await MaintenanceJobCoreService.enqueue(
                s,
                kind=MaintenanceJobKind.AGENT_DELETE,
                target_id=target,
                owner_id=admin_id,
                actor_is_admin=True,
            )
    assert refused.value.status_code == 409
    assert refused.value.details == {"job_id": str(first.id)}
    assert await _stored(worker_db, first.id) == (MaintenanceJobStatus.QUEUED, None)
