"""A token create racing a password change, on two real sessions: whichever
commits first, no working token is left. The request runs what POST
/profile/api-tokens runs (get_current_user_web, then
ProfileViewService.create_api_token, then the commit `get_db` makes, which
stamps the session row); the change runs in another session. A change that
ends the session first leaves the create's stamp matching no row, so it rolls
back; a create that writes first is waited for, and its token revoked.
"""

from __future__ import annotations

import asyncio

import pytest
from app.core.security import get_current_user_web
from app.db.commit_conditions import judge
from app.main import app
from app.models.enum_model import ApiTokenAccess
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.views.profile_view_service import ProfileViewService
from fixtures.factories import make_user
from starlette.requests import Request

pytestmark = pytest.mark.integration

OLD = "TestPass123!"
NEW = "Fresh-Harbor-Lantern-93!"


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "app": app,
            "method": "POST",
            "scheme": "https",
            "server": ("testserver", 443),
            "root_path": "",
            "path": "/profile/api-tokens",
            "headers": [],
            "query_string": b"",
        }
    )


async def _seed(worker_db, username: str):
    async with worker_db() as s:
        user = make_user(role="admin", username=username)
        s.add(user)
        await s.commit()
        uid = user.id
    async with worker_db() as s:
        _, token = await AuthCoreService().create_session(s, uid)
        await s.commit()
    return uid, token


async def _token_works(worker_db, plaintext: str | None) -> bool:
    if plaintext is None:
        return False
    async with worker_db() as s:
        return await ApiTokenCoreService.authenticate(s, plaintext) is not None


async def _tokens_for(worker_db, uid) -> int:
    async with worker_db() as s:
        return len(await ApiTokenCoreService.list_tokens(s, uid))


async def test_change_commits_between_admission_and_insert(worker_db) -> None:
    """The claimed window: admitted, then the change commits, then the insert."""
    uid, cookie = await _seed(worker_db, "va7-after")
    req = worker_db()
    plaintext = None
    outcome = "committed"
    try:
        admitted = await get_current_user_web(_request(), req, cookie)
        async with worker_db() as cp:
            await AuthCoreService().change_password(cp, uid, OLD, NEW)
            await cp.commit()
        try:
            ctx = await ProfileViewService.create_api_token(
                req, _request(), admitted, "race-c", None, ApiTokenAccess.FULL
            )
            plaintext = ctx["created_token"]
            await judge(req)
            await req.commit()
        except Exception as exc:  # what the real get_db would see
            outcome = f"{type(exc).__name__}: {exc}"
            await req.rollback()
    finally:
        await req.close()
    assert not await _token_works(worker_db, plaintext), outcome
    assert await _tokens_for(worker_db, uid) == 0


async def test_change_in_flight_when_insert_flushes(worker_db) -> None:
    """The change has deleted the session (uncommitted) when the create commits."""
    uid, cookie = await _seed(worker_db, "va7-inflight")
    req = worker_db()
    cp = worker_db()
    plaintext = None
    outcome = "committed"
    try:
        admitted = await get_current_user_web(_request(), req, cookie)
        await AuthCoreService().change_password(cp, uid, OLD, NEW)

        async def create():
            ctx = await ProfileViewService.create_api_token(
                req, _request(), admitted, "race-b", None, ApiTokenAccess.FULL
            )
            await judge(req)
            await req.commit()
            return ctx["created_token"]

        task = asyncio.create_task(create())
        await asyncio.sleep(0.5)
        blocked = not task.done()
        await cp.commit()
        try:
            plaintext = await task
        except Exception as exc:
            outcome = f"{type(exc).__name__}: {exc}"
            await req.rollback()
    finally:
        await req.close()
        await cp.close()
    assert blocked, "the create did not wait on the change's deleted session row"
    assert not await _token_works(worker_db, plaintext), outcome


async def test_insert_flushed_before_change_deletes(worker_db) -> None:
    """The create has flushed (holding the session row) when the change runs."""
    uid, cookie = await _seed(worker_db, "va7-before")
    req = worker_db()
    cp = worker_db()
    try:
        admitted = await get_current_user_web(_request(), req, cookie)
        ctx = await ProfileViewService.create_api_token(
            req, _request(), admitted, "race-a", None, ApiTokenAccess.FULL
        )
        plaintext = ctx["created_token"]

        async def change():
            await AuthCoreService().change_password(cp, uid, OLD, NEW)
            await cp.commit()

        task = asyncio.create_task(change())
        await asyncio.sleep(0.5)
        blocked = not task.done()
        await judge(req)
        await req.commit()
        await task
    finally:
        await req.close()
        await cp.close()
    assert blocked, "the change did not wait on the create's held session row"
    assert not await _token_works(worker_db, plaintext)
