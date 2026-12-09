"""A request never rides on another user's maintenance job.

A delete of an agent or status page is keyed by its target, so while one user's
delete of it is in flight a second user's is refused (409, naming the job)
rather than answered with the first user's job, whose owner could then cancel
it. A repeat by the same user is their own job. Once the job ends, anyone may
ask again. Whatever the owner does meanwhile (cancel, queue again, as fast as
they like), another user's request is answered 409 or with a job of its own,
never a 500.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_worker import HANDLERS, process_next_job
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
KIND = MaintenanceJobKind.STATUS_PAGE_DELETE


async def _user(db: AsyncSession, role: str) -> User:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    return user


async def _enqueue(db: AsyncSession, target: UUID, owner_id: UUID, **kw):
    return await MaintenanceJobCoreService.enqueue(
        db, kind=kw.pop("kind", KIND), target_id=target, owner_id=owner_id, **kw
    )


def _refused_as_queued(refused: DuplicateResourceException, job_id: UUID) -> None:
    assert refused.status_code == 409
    assert refused.error_code == "JOB_QUEUED"
    assert refused.details == {"job_id": str(job_id)}
    assert refused.message == (
        f"A status page delete of this target is already queued (job {job_id})"
    )


# ── Core ─────────────────────────────────────────────────────────────────────


async def test_another_users_request_for_an_in_flight_target_is_409_naming_the_job(
    db: AsyncSession,
) -> None:
    a_id = (await _user(db, "editor")).id
    b_id = (await _user(db, "admin")).id
    target = uuid4()
    first = await _enqueue(db, target, a_id)

    with pytest.raises(DuplicateResourceException) as refused:
        await _enqueue(db, target, b_id)

    _refused_as_queued(refused.value, first.id)
    rows = (
        await db.scalars(
            select(MaintenanceJob).where(MaintenanceJob.target_id == target)
        )
    ).all()
    assert [(r.id, r.owner_id) for r in rows] == [(first.id, a_id)]


async def test_the_same_users_repeat_gets_their_own_job(db: AsyncSession) -> None:
    a_id = (await _user(db, "editor")).id
    target = uuid4()
    first = await _enqueue(db, target, a_id)

    repeat = await _enqueue(db, target, a_id)

    assert (repeat.id, repeat.owner_id) == (first.id, a_id)


async def test_the_owner_cancels_and_another_user_may_then_ask(
    db: AsyncSession,
) -> None:
    a_id = (await _user(db, "editor")).id
    b_id = (await _user(db, "editor")).id
    target = uuid4()
    first = await _enqueue(db, target, a_id)

    cancelled = await MaintenanceJobCoreService.cancel(
        db, first.id, a_id, actor_is_admin=False
    )
    assert (cancelled.status, cancelled.error) == (
        MaintenanceJobStatus.FAILED,
        CANCELLED_ERROR,
    )

    mine = await _enqueue(db, target, b_id)
    assert mine.id != first.id
    assert (mine.owner_id, mine.status) == (b_id, MaintenanceJobStatus.QUEUED)


async def test_an_admins_request_cancels_another_users_job(db: AsyncSession) -> None:
    a_id = (await _user(db, "editor")).id
    admin_id = (await _user(db, "admin")).id
    first = await _enqueue(db, uuid4(), a_id)

    cancelled = await MaintenanceJobCoreService.cancel(
        db, first.id, admin_id, actor_is_admin=True
    )

    assert cancelled.error == CANCELLED_ERROR


async def test_the_same_owner_with_other_rights_is_409_and_never_merges(
    db: AsyncSession,
) -> None:
    admin_id = (await _user(db, "admin")).id
    target = uuid4()
    first = await _enqueue(
        db,
        target,
        admin_id,
        kind=MaintenanceJobKind.AGENT_DELETE,
        actor_is_admin=False,
    )

    with pytest.raises(DuplicateResourceException):
        await _enqueue(
            db,
            target,
            admin_id,
            kind=MaintenanceJobKind.AGENT_DELETE,
            actor_is_admin=True,
        )

    rows = (
        await db.scalars(
            select(MaintenanceJob).where(MaintenanceJob.target_id == target)
        )
    ).all()
    assert [r.id for r in rows] == [first.id]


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


async def _page(db: AsyncSession) -> UUID:
    page = StatusPage(name="p", slug=f"p-{uuid4().hex[:8]}", items=[])
    db.add(page)
    await db.flush()
    return page.id


async def test_the_api_refuses_another_users_status_page_delete_until_the_job_ends(
    db: AsyncSession, client: AsyncClient
) -> None:
    page_id = await _page(db)
    editor = await _user(db, "editor")
    admin = await _user(db, "admin")
    editor_h = await _token(db, editor, ["*"])
    admin_h = await _token(db, admin, ["*"])

    first = await client.delete(
        f"/api/v1/admin/status-pages/{page_id}", headers=editor_h
    )
    assert first.status_code == 202, first.text
    job_id = api_body(first)["id"]

    second = await client.delete(
        f"/api/v1/admin/status-pages/{page_id}", headers=admin_h
    )
    assert second.status_code == 409, second.text
    body = api_body(second)
    assert body["error"] == "JOB_QUEUED"
    assert body["detail"] == {"job_id": job_id}
    assert job_id in body["message"]

    resp = await client.post(f"{JOBS}/{job_id}/cancel", headers=editor_h)
    assert resp.status_code == 200, resp.text

    again = await client.delete(
        f"/api/v1/admin/status-pages/{page_id}", headers=admin_h
    )
    assert again.status_code == 202, again.text
    assert api_body(again)["id"] != job_id
    assert api_body(again)["owner_id"] == str(admin.id)


async def test_the_api_refuses_another_editors_agent_delete_naming_the_job(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    a_h = await _token(db, await _user(db, "editor"), ["*"])
    b_h = await _token(db, await _user(db, "editor"), ["*"])

    first = await client.delete(f"/api/v1/admin/agents/{agent.id}", headers=a_h)
    assert first.status_code == 202, first.text
    second = await client.delete(f"/api/v1/admin/agents/{agent.id}", headers=b_h)

    assert second.status_code == 409, second.text
    body = api_body(second)
    assert body["error"] == "JOB_QUEUED"
    assert body["detail"] == {"job_id": api_body(first)["id"]}
    assert body["message"].startswith(
        "An agent delete of this target is already queued"
    )


async def test_the_owners_repeat_through_the_api_is_their_own_job(
    db: AsyncSession, client: AsyncClient
) -> None:
    page_id = await _page(db)
    h = await _token(db, await _user(db, "editor"), ["*"])

    first = await client.delete(f"/api/v1/admin/status-pages/{page_id}", headers=h)
    repeat = await client.delete(f"/api/v1/admin/status-pages/{page_id}", headers=h)

    assert repeat.status_code == 202, repeat.text
    assert api_body(repeat)["id"] == api_body(first)["id"]


# ── Web ──────────────────────────────────────────────────────────────────────


async def _web(db: AsyncSession, user: User) -> AsyncClient:
    _, token = await AuthCoreService().create_session(db, user.id)
    c = AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    )
    c.cookies.set(settings.security.session_cookie_name, token)
    return c


async def test_the_web_tells_another_user_the_status_page_delete_is_already_queued(
    db: AsyncSession,
) -> None:
    page_id = await _page(db)
    a = await _user(db, "editor")
    b = await _user(db, "editor")

    async with await _web(db, a) as c:
        first = await c.delete(
            f"/status-pages/{page_id}", headers={"HX-Request": "true"}
        )
    assert first.status_code == 200, first.text

    async with await _web(db, b) as c:
        resp = await c.delete(
            f"/status-pages/{page_id}", headers={"HX-Request": "true"}
        )

    assert resp.status_code == 409, resp.text
    assert resp.headers.get("hx-reswap") == "none"
    assert "already queued" in resp.headers["hx-trigger"]


async def test_the_web_tells_another_user_the_agent_delete_is_already_queued(
    db: AsyncSession,
) -> None:
    agent = make_agent(agent_name="doomed")
    db.add(agent)
    await db.flush()
    agent_id = agent.id
    a = await _user(db, "editor")
    b = await _user(db, "editor")

    for user, status in ((a, 200), (b, 409)):
        async with await _web(db, user) as c:
            resp = await c.request(
                "DELETE",
                f"/agents/{agent_id}",
                headers={"HX-Request": "true"},
                data={"confirm_name": "doomed"},
            )
        assert resp.status_code == status, resp.text

    assert resp.headers["HX-Retarget"] == f"#agent-delete-error-{agent_id}"
    assert "already queued" in resp.text


# ── Against the owner churning (really committed) ────────────────────────────


async def _users(worker_db, *roles: str) -> list[UUID]:
    ids = []
    async with worker_db() as s:
        for role in roles:
            user = make_user(role=role)
            s.add(user)
            ids.append(user.id)
        await s.commit()
    return ids


async def _committed_enqueue(worker_db, target: UUID, owner_id: UUID):
    async with worker_db() as s:
        job = await MaintenanceJobCoreService.enqueue(
            s, kind=KIND, target_id=target, owner_id=owner_id
        )
        await s.commit()
    return job


async def _committed_cancel(worker_db, job_id: UUID, actor_id: UUID) -> None:
    async with worker_db() as s:
        await MaintenanceJobCoreService.cancel(
            s, job_id, actor_id, actor_is_admin=False
        )
        await s.commit()


async def _in_flight(worker_db, target: UUID) -> list[MaintenanceJob]:
    async with worker_db() as s:
        rows = (
            await s.scalars(
                select(MaintenanceJob).where(MaintenanceJob.target_id == target)
            )
        ).all()
    return [
        r
        for r in rows
        if r.status in (MaintenanceJobStatus.QUEUED, MaintenanceJobStatus.RUNNING)
    ]


def _pause_each(monkeypatch, name: str, when=lambda *a, **k: True):
    """Pause every call of MaintenanceJobCRUD.<name> that `when` picks, one
    release Event per call, handed out on the returned queue."""
    original = getattr(MaintenanceJobCRUD, name)
    paused: asyncio.Queue[asyncio.Event] = asyncio.Queue()

    async def wrapper(*args, **kwargs):
        if when(*args, **kwargs):
            release = asyncio.Event()
            await paused.put(release)
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(MaintenanceJobCRUD, name, staticmethod(wrapper))
    return paused


async def test_an_owner_cancelling_in_the_window_leaves_the_other_request_its_own_job(
    worker_db, monkeypatch
) -> None:
    """B's insert conflicts; A cancels before B reads the job: B queues its own."""
    a, b = await _users(worker_db, "editor", "editor")
    target = uuid4()
    first = await _committed_enqueue(worker_db, target, a)
    paused = _pause_each(monkeypatch, "get_inflight_for_target")

    requesting = asyncio.create_task(_committed_enqueue(worker_db, target, b))
    release = await asyncio.wait_for(paused.get(), 5)
    await _committed_cancel(worker_db, first.id, a)
    release.set()
    mine = await requesting

    assert mine.id != first.id and mine.owner_id == b
    assert [r.id for r in await _in_flight(worker_db, target)] == [mine.id]


async def test_an_owner_cancelling_and_queueing_again_in_the_window_is_409(
    worker_db, monkeypatch
) -> None:
    a, b = await _users(worker_db, "editor", "editor")
    target = uuid4()
    current = await _committed_enqueue(worker_db, target, a)
    paused = _pause_each(monkeypatch, "get_inflight_for_target")

    requesting = asyncio.create_task(_committed_enqueue(worker_db, target, b))
    release = await asyncio.wait_for(paused.get(), 5)
    await _committed_cancel(worker_db, current.id, a)
    current = await _committed_enqueue(worker_db, target, a)
    release.set()

    with pytest.raises(DuplicateResourceException) as refused:
        await requesting
    assert refused.value.error_code == "JOB_QUEUED"
    assert refused.value.details == {"job_id": str(current.id)}


async def test_an_owner_churning_through_the_retry_makes_the_other_request_busy_not_500(
    worker_db, monkeypatch
) -> None:
    """The in-flight job ends in the window, B retries its insert once, A queues
    again and cancels again in that window too: B is told the target is busy."""
    a, b = await _users(worker_db, "editor", "editor")
    target = uuid4()
    current = await _committed_enqueue(worker_db, target, a)
    b_inserts = {"n": 0}

    def b_retry(*args, **kwargs) -> bool:
        if kwargs.get("owner_id") != b:
            return False
        b_inserts["n"] += 1
        return b_inserts["n"] == 2

    paused_read = _pause_each(monkeypatch, "get_inflight_for_target")
    paused_insert = _pause_each(monkeypatch, "insert", b_retry)

    requesting = asyncio.create_task(_committed_enqueue(worker_db, target, b))
    release = await asyncio.wait_for(paused_read.get(), 5)
    await _committed_cancel(worker_db, current.id, a)
    release.set()
    release = await asyncio.wait_for(paused_insert.get(), 5)
    current = await _committed_enqueue(worker_db, target, a)
    release.set()
    release = await asyncio.wait_for(paused_read.get(), 5)
    await _committed_cancel(worker_db, current.id, a)
    release.set()

    with pytest.raises(DuplicateResourceException) as refused:
        await requesting
    assert refused.value.status_code == 409
    assert refused.value.error_code == "TARGET_BUSY"
    assert await _in_flight(worker_db, target) == []


@pytest.mark.parametrize("cancel_commits", [True, False])
async def test_an_insert_behind_an_uncommitted_cancel(
    worker_db, cancel_commits: bool
) -> None:
    a, b = await _users(worker_db, "editor", "editor")
    target = uuid4()
    first = await _committed_enqueue(worker_db, target, a)

    async with worker_db() as cancel:
        await MaintenanceJobCoreService.cancel(
            cancel, first.id, a, actor_is_admin=False
        )
        requesting = asyncio.create_task(_committed_enqueue(worker_db, target, b))
        await asyncio.sleep(0.5)
        assert not requesting.done(), "the insert did not wait for the cancel"
        if cancel_commits:
            await cancel.commit()
        else:
            await cancel.rollback()

    if cancel_commits:
        mine = await requesting
        assert mine.id != first.id and mine.owner_id == b
    else:
        with pytest.raises(DuplicateResourceException) as refused:
            await requesting
        assert refused.value.details == {"job_id": str(first.id)}
    assert len(await _in_flight(worker_db, target)) == 1


async def test_cancels_requests_and_claims_racing_never_hand_one_user_anothers_job(
    worker_db, monkeypatch
) -> None:
    async def handler(db, job) -> None:
        await asyncio.sleep(0.01)

    monkeypatch.setitem(HANDLERS, KIND, handler)
    a, b, c = await _users(worker_db, "editor", "editor", "editor")
    for _ in range(25):
        target = uuid4()
        first = await _committed_enqueue(worker_db, target, a)

        async def cancel(job_id: UUID = first.id) -> None:
            # The worker may have claimed it first: then the cancel is refused.
            with contextlib.suppress(MaintenanceJobStartedException):
                await _committed_cancel(worker_db, job_id, a)

        async def request(owner_id: UUID, target: UUID = target):
            try:
                return await _committed_enqueue(worker_db, target, owner_id)
            except DuplicateResourceException as refused:
                assert refused.error_code in ("JOB_QUEUED", "TARGET_BUSY")
                return None

        _, got_b, got_c, _ = await asyncio.gather(
            cancel(), request(b), request(c), process_next_job()
        )

        assert len(await _in_flight(worker_db, target)) <= 1
        for requester, got in ((b, got_b), (c, got_c)):
            if got is not None:
                assert got.owner_id == requester
        while await process_next_job():
            pass
