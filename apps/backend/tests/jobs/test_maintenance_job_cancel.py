"""A maintenance job is cancelled only while it is queued.

A cancelled job is `failed` with the error "Cancelled before it ran": API v1's
statuses hold it, with no new one.

A running job commits its entries in savepoints, so stopping one would leave it
half applied: only a queued job is cancelled, and a running or finished one is
refused with 409. The cancel is one conditional update (`WHERE status =
'queued'`), so it and the worker's claim (FOR UPDATE SKIP LOCKED) never both
win. The job's owner cancels it, or an admin whose request may act as one (the
web's role; by the API and MCP, a token granting `checks:admin`); another
editor, and an admin's token scoped short of that, are refused. A job handed
to a second user's request (`shared`) stands for both, so only an admin's
request cancels it; its owner and the other requester are told so (409).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_worker import HANDLERS, process_next_job
from app.core.authorization.scopes import scope_grants
from app.core.config import settings
from app.core.exceptions import (
    AuthorizationException,
    MaintenanceJobSharedException,
    MaintenanceJobStartedException,
    NotFoundException,
)
from app.core.rate_limit import limiter
from app.crud.maintenance_job_crud import MaintenanceJobCRUD
from app.main import app
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.models.status_page_model import StatusPage
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.maintenance_job_core_service import (
    CANCELLED_ERROR,
    MaintenanceJobCoreService,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

JOBS = "/api/v1/admin/maintenance-jobs"
READ_WRITE = ["*:read", "*:write"]  # the web form's "Read and write" token


async def _user(db: AsyncSession, role: str) -> User:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    return user


async def _job(
    db: AsyncSession,
    owner_id: UUID | None,
    status: MaintenanceJobStatus = MaintenanceJobStatus.QUEUED,
    kind: MaintenanceJobKind = MaintenanceJobKind.BULK_CHECK_DELETE,
) -> UUID:
    job = MaintenanceJob(
        id=uuid4(),
        kind=kind,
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

    job = await MaintenanceJobCoreService.cancel(
        db, job_id, owner.id, actor_is_admin=False
    )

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
        await MaintenanceJobCoreService.cancel(
            db, job_id, owner.id, actor_is_admin=False
        )

    assert refused.value.status_code == 409
    assert await _status(db, job_id) == status


async def test_another_editor_is_refused_and_an_admin_is_not(db: AsyncSession) -> None:
    owner_id = (await _user(db, "editor")).id
    other_id = (await _user(db, "editor")).id
    admin_id = (await _user(db, "admin")).id
    job_id = await _job(db, owner_id)

    with pytest.raises(AuthorizationException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, other_id, actor_is_admin=False
        )
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED

    job = await MaintenanceJobCoreService.cancel(
        db, job_id, admin_id, actor_is_admin=True
    )
    assert (job.status, job.error) == (MaintenanceJobStatus.FAILED, CANCELLED_ERROR)


async def test_an_admin_whose_request_cannot_act_as_one_is_refused_another_users_job(
    db: AsyncSession,
) -> None:
    """An admin's request scoped short of `checks:admin` is an editor's."""
    owner_id = (await _user(db, "admin")).id
    admin_id = (await _user(db, "admin")).id
    job_id = await _job(db, owner_id, kind=MaintenanceJobKind.BULK_CHECK_IMPORT)

    with pytest.raises(AuthorizationException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, admin_id, actor_is_admin=False
        )
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_a_request_marked_admin_by_a_user_no_longer_admin_is_refused(
    db: AsyncSession,
) -> None:
    """`actor_is_admin` is the request's; the user is still re-read as an admin."""
    owner_id = (await _user(db, "editor")).id
    demoted_id = (await _user(db, "editor")).id
    job_id = await _job(db, owner_id)

    with pytest.raises(AuthorizationException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, demoted_id, actor_is_admin=True
        )
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_an_owner_no_longer_an_active_editor_is_refused(
    db: AsyncSession,
) -> None:
    owner_ids = [(await _user(db, "viewer")).id, (await _inactive_editor(db)).id]
    for owner_id in owner_ids:
        job_id = await _job(db, owner_id)
        with pytest.raises(AuthorizationException):
            await MaintenanceJobCoreService.cancel(
                db, job_id, owner_id, actor_is_admin=False
            )
        assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def _inactive_editor(db: AsyncSession) -> User:
    user = make_user(role="editor", is_active=False)
    db.add(user)
    await db.flush()
    return user


async def test_an_unknown_job_is_not_found(db: AsyncSession) -> None:
    admin = await _user(db, "admin")
    with pytest.raises(NotFoundException):
        await MaintenanceJobCoreService.cancel(
            db, uuid4(), admin.id, actor_is_admin=True
        )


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
        await MaintenanceJobCoreService.cancel(
            s, job_id, owner_id, actor_is_admin=False
        )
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
                await MaintenanceJobCoreService.cancel(
                    s, job_id, owner_id, actor_is_admin=False
                )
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
        await MaintenanceJobCoreService.cancel(
            cancel, job_id, owner_id, actor_is_admin=False
        )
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
                    await MaintenanceJobCoreService.cancel(
                        s, job_id, owner_id, actor_is_admin=False
                    )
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


async def test_an_admins_read_write_token_cannot_queue_an_import(
    db: AsyncSession, client: AsyncClient
) -> None:
    """The rule the cancel follows: a "Read and write" token is no admin's."""
    admin = await _user(db, "admin")
    agent = make_agent()
    db.add(agent)
    await db.flush()
    assert not scope_grants(tuple(READ_WRITE), "checks:admin")
    resp = await client.post(
        f"/api/v1/admin/agents/{agent.id}/checks/import",
        headers=await _token(db, admin, READ_WRITE),
        json={"checks": [], "mode": "skip"},
    )
    assert resp.status_code == 403, resp.text


async def test_an_admins_read_write_token_cannot_cancel_another_admins_import(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "admin")
    job_id = await _job(db, owner.id, kind=MaintenanceJobKind.BULK_CHECK_IMPORT)
    other_admin = await _user(db, "admin")

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, other_admin, READ_WRITE)
    )

    assert resp.status_code == 403, resp.text
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_an_admins_jobs_write_token_cannot_cancel_an_editors_bulk_delete(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    admin = await _user(db, "admin")

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, admin, ["jobs:write"])
    )

    assert resp.status_code == 403, resp.text
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_an_admins_full_token_cancels_another_admins_import(
    db: AsyncSession, client: AsyncClient
) -> None:
    owner = await _user(db, "admin")
    job_id = await _job(db, owner.id, kind=MaintenanceJobKind.BULK_CHECK_IMPORT)
    admin = await _user(db, "admin")

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, admin, ["*"])
    )

    assert resp.status_code == 200, resp.text
    await _assert_cancelled(db, job_id)


async def test_an_admins_read_write_token_cancels_its_own_job(
    db: AsyncSession, client: AsyncClient
) -> None:
    """The owner's branch needs no admin scope: one's own job is one's own."""
    owner = await _user(db, "admin")
    job_id = await _job(db, owner.id)

    resp = await client.post(
        f"{JOBS}/{job_id}/cancel", headers=await _token(db, owner, READ_WRITE)
    )

    assert resp.status_code == 200, resp.text
    await _assert_cancelled(db, job_id)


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


async def test_the_web_refuses_an_editor_another_users_agent_delete(
    db: AsyncSession,
) -> None:
    owner = await _user(db, "admin")
    job_id = await _job(db, owner.id, kind=MaintenanceJobKind.AGENT_DELETE)
    editor = await _user(db, "editor")

    async with await _web(db, editor) as c:
        resp = await c.post(
            f"/maintenance/{job_id}/cancel", headers={"HX-Request": "true"}
        )

    assert resp.status_code == 403, resp.text
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_the_web_admin_cancels_another_users_job(db: AsyncSession) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)

    async with await _web(db, await _user(db, "admin")) as c:
        resp = await c.post(
            f"/maintenance/{job_id}/cancel", headers={"HX-Request": "true"}
        )

    assert resp.status_code == 200, resp.text
    await _assert_cancelled(db, job_id)


async def test_a_cross_site_web_cancel_is_refused(db: AsyncSession) -> None:
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    async with await _web(db, owner) as c:
        resp = await c.post(
            f"/maintenance/{job_id}/cancel",
            headers={
                "HX-Request": "true",
                "Origin": "https://evil.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
    assert resp.status_code == 403, resp.text
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_a_refused_web_cancel_leaves_the_polling_div_alone(
    db: AsyncSession,
) -> None:
    """A 409 to the partial's Cancel is a toast with `HX-Reswap: none`, so the
    polling div is not replaced and the poll goes on."""
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id, MaintenanceJobStatus.RUNNING)
    async with await _web(db, owner) as c:
        resp = await c.post(
            f"/maintenance/{job_id}/cancel", headers={"HX-Request": "true"}
        )
    assert resp.status_code == 409
    assert resp.headers.get("hx-reswap") == "none"
    assert "showToast" in json.loads(resp.headers["hx-trigger"])
    assert "HX-Error-Swap" not in resp.headers


@pytest.mark.parametrize(
    "status",
    [
        MaintenanceJobStatus.RUNNING,
        MaintenanceJobStatus.DONE,
        MaintenanceJobStatus.FAILED,
    ],
)
async def test_the_poll_answer_for_a_job_no_longer_queued_has_no_cancel(
    db: AsyncSession, status: MaintenanceJobStatus
) -> None:
    """Only a queued job's poll answer offers Cancel, so a later poll never
    brings the button back once the job is cancelled or picked up."""
    owner = await _user(db, "admin")
    job_id = await _job(db, owner.id, status)
    async with await _web(db, owner) as c:
        resp = await c.get(
            f"/maintenance/{job_id}/status", headers={"HX-Request": "true"}
        )
    assert resp.status_code == 200, resp.text
    assert f"/maintenance/{job_id}/cancel" not in resp.text


async def test_the_cancel_button_takes_over_the_polls_request(
    db: AsyncSession,
) -> None:
    """The button's request syncs on the polling div and replaces a poll in
    flight, so an answer the poll had read as queued never lands after the
    cancel's and brings the button back."""
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id)
    async with await _web(db, owner) as c:
        resp = await c.get(
            f"/maintenance/{job_id}/status", headers={"HX-Request": "true"}
        )
    assert f'hx-sync="#maintenance-{job_id}:replace"' in resp.text


# ── Queueing again ───────────────────────────────────────────────────────────


async def test_a_repeat_after_a_cancel_is_a_new_queued_job(db: AsyncSession) -> None:
    owner = await _user(db, "editor")
    target = uuid4()
    first = await MaintenanceJobCoreService.enqueue(
        db,
        kind=MaintenanceJobKind.AGENT_DELETE,
        target_id=target,
        owner_id=owner.id,
        actor_is_admin=False,
    )
    await MaintenanceJobCoreService.cancel(db, first.id, owner.id, actor_is_admin=False)
    again = await MaintenanceJobCoreService.enqueue(
        db,
        kind=MaintenanceJobKind.AGENT_DELETE,
        target_id=target,
        owner_id=owner.id,
        actor_is_admin=True,
    )
    assert again.id != first.id
    assert again.status == MaintenanceJobStatus.QUEUED


# ── A job handed to a second request ─────────────────────────────────────────


async def _page(db: AsyncSession) -> UUID:
    page = StatusPage(name="p", slug=f"p-{uuid4().hex[:8]}", items=[])
    db.add(page)
    await db.flush()
    return page.id


async def test_a_second_owners_request_shares_the_job_and_a_repeat_does_not(
    db: AsyncSession,
) -> None:
    owner_id = (await _user(db, "editor")).id
    other_id = (await _user(db, "editor")).id
    target = uuid4()

    async def enqueue(requester: UUID):
        return await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.STATUS_PAGE_DELETE,
            target_id=target,
            owner_id=requester,
        )

    first = await enqueue(owner_id)
    repeat = await enqueue(owner_id)
    assert (repeat.id, repeat.shared) == (first.id, False)

    merged = await enqueue(other_id)
    assert (merged.id, merged.shared, merged.owner_id) == (first.id, True, owner_id)


async def test_an_editor_cannot_withdraw_an_admins_request_merged_into_their_job(
    db: AsyncSession, client: AsyncClient
) -> None:
    """Editor A queues a page delete; admin B sends the same delete and is
    answered with A's job. A cancelling it would withdraw B's accepted delete."""
    page_id = await _page(db)
    editor = await _user(db, "editor")
    admin = await _user(db, "admin")
    editor_h = await _token(db, editor, ["*"])
    admin_h = await _token(db, admin, ["*"])

    first = await client.delete(
        f"/api/v1/admin/status-pages/{page_id}", headers=editor_h
    )
    assert first.status_code == 202, first.text
    second = await client.delete(
        f"/api/v1/admin/status-pages/{page_id}", headers=admin_h
    )
    assert second.status_code == 202, second.text
    job_id = api_body(second)["id"]
    assert job_id == api_body(first)["id"]
    assert api_body(second)["owner_id"] == str(editor.id)
    assert api_body(second)["shared"] is True

    resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=editor_h)

    assert resp.status_code == 409, resp.text
    assert api_body(resp)["error"] == "JOB_SHARED"
    assert await _status(db, UUID(job_id)) == MaintenanceJobStatus.QUEUED

    resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=admin_h)
    assert resp.status_code == 200, resp.text
    await _assert_cancelled(db, UUID(job_id))


async def test_a_requester_merged_into_another_editors_job_is_told_an_admin_can_cancel_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    """Editor B's agent delete is answered with editor A's job: B's cancel of
    the id it was given says why it is refused, not a bare 403."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    a = await _user(db, "editor")
    b = await _user(db, "editor")
    a_h, b_h = await _token(db, a, ["*"]), await _token(db, b, ["*"])

    first = await client.delete(f"/api/v1/admin/agents/{agent.id}", headers=a_h)
    assert first.status_code == 202, first.text
    second = await client.delete(f"/api/v1/admin/agents/{agent.id}", headers=b_h)
    assert second.status_code == 202, second.text
    job_id = api_body(second)["id"]
    assert job_id == api_body(first)["id"]

    for headers in (b_h, a_h):
        resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=headers)
        assert resp.status_code == 409, resp.text
        body = api_body(resp)
        assert body["error"] == "JOB_SHARED"
        assert body["message"] == (
            "This job also carries another request; an admin can cancel it"
        )
    assert await _status(db, UUID(job_id)) == MaintenanceJobStatus.QUEUED


async def test_a_shared_job_offers_cancel_to_an_admin_alone_on_the_web(
    db: AsyncSession,
) -> None:
    owner = await _user(db, "editor")
    job = MaintenanceJob(
        id=uuid4(),
        kind=MaintenanceJobKind.BULK_CHECK_DELETE,
        target_id=uuid4(),
        params={"check_ids": []},
        status=MaintenanceJobStatus.QUEUED,
        owner_id=owner.id,
        shared=True,
    )
    db.add(job)
    await db.flush()
    job_id = job.id
    cancel_url = f"/maintenance/{job_id}/cancel"

    async with await _web(db, owner) as c:
        resp = await c.get(
            f"/maintenance/{job_id}/status", headers={"HX-Request": "true"}
        )
    assert cancel_url not in resp.text

    async with await _web(db, await _user(db, "admin")) as c:
        resp = await c.get(
            f"/maintenance/{job_id}/status", headers={"HX-Request": "true"}
        )
    assert cancel_url in resp.text


async def test_a_lone_owner_cancels_their_status_page_delete(
    db: AsyncSession, client: AsyncClient
) -> None:
    page_id = await _page(db)
    editor = await _user(db, "editor")
    h = await _token(db, editor, ["*"])
    first = await client.delete(f"/api/v1/admin/status-pages/{page_id}", headers=h)
    job_id = api_body(first)["id"]
    resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=h)
    assert resp.status_code == 200, resp.text


async def test_an_owner_now_a_viewer_is_refused_whatever_the_request(
    db: AsyncSession,
) -> None:
    owner_id = (await _user(db, "viewer")).id
    job_id = await _job(db, owner_id)
    for flag in (False, True):
        with pytest.raises(AuthorizationException):
            await MaintenanceJobCoreService.cancel(
                db, job_id, owner_id, actor_is_admin=flag
            )
    assert await _status(db, job_id) == MaintenanceJobStatus.QUEUED


async def test_an_ownerless_job_needs_an_admins_request(db: AsyncSession) -> None:
    editor_id = (await _user(db, "editor")).id
    admin_id = (await _user(db, "admin")).id
    job_id = await _job(db, None, kind=MaintenanceJobKind.STATUS_PAGE_DELETE)

    with pytest.raises(AuthorizationException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, editor_id, actor_is_admin=True
        )
    with pytest.raises(AuthorizationException):
        await MaintenanceJobCoreService.cancel(
            db, job_id, admin_id, actor_is_admin=False
        )
    done = await MaintenanceJobCoreService.cancel(
        db, job_id, admin_id, actor_is_admin=True
    )
    assert done.status == MaintenanceJobStatus.FAILED


async def test_a_jobs_admin_token_without_checks_admin_cannot_cancel_another_users_job(
    db: AsyncSession, client: AsyncClient
) -> None:
    """jobs:admin implies neither jobs:write nor checks:admin."""
    owner = await _user(db, "editor")
    job_id = await _job(db, owner.id, kind=MaintenanceJobKind.BULK_CHECK_IMPORT)
    admin = await _user(db, "admin")
    for scopes in (["jobs:admin"], ["jobs:admin", "jobs:write"]):
        resp = await client.post(
            f"{JOBS}/{job_id}/cancel", headers=await _token(db, admin, scopes)
        )
        assert resp.status_code == 403, (scopes, resp.text)
    resp = await client.post(
        f"{JOBS}/{job_id}/cancel",
        headers=await _token(db, admin, ["jobs:write", "checks:admin"]),
    )
    assert resp.status_code == 200, resp.text


async def test_an_owners_cancel_behind_a_hand_off_to_another_request_is_refused(
    worker_db,
) -> None:
    """The hand-off holds the row: the owner's cancel waits for it, then finds
    the job shared and is refused; the other request is never withdrawn."""
    owner_id, job_id = await _seed(worker_db)

    async with worker_db() as hand_off:
        assert await MaintenanceJobCRUD.mark_shared(hand_off, job_id)

        async def cancel() -> None:
            async with worker_db() as s:
                await MaintenanceJobCoreService.cancel(
                    s, job_id, owner_id, actor_is_admin=False
                )
                await s.commit()

        cancelling = asyncio.create_task(cancel())
        await asyncio.sleep(0.5)
        assert not cancelling.done(), "the cancel did not wait for the hand-off"
        await hand_off.commit()

    with pytest.raises(MaintenanceJobSharedException):
        await cancelling
    async with worker_db() as s:
        assert await _status(s, job_id) == MaintenanceJobStatus.QUEUED
