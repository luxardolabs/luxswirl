"""A lock that has run out starts the failure count again: one wrong guess
after it never locks the account anew. A right password, or an admin's
unlock, resets the count.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.user_model import User
from app.services.core.user_core_service import UserCoreService
from fixtures.acting_admin import an_admin
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

pytestmark = pytest.mark.integration

RIGHT = "TestPass123!"
WRONG = "guess-Wrong1!"


def _client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    )


@pytest.fixture
def auth_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _seed(worker_db, username: str) -> None:
    async with worker_db() as s:
        s.add(make_user(username=username))
        await s.commit()


async def _stored(worker_db, username: str) -> User:
    async with worker_db() as s:
        return (await s.scalars(select(User).where(User.username == username))).one()


async def _post(c: AsyncClient, username: str, password: str) -> int:
    r = await c.post(
        app.url_path_for("auth.login"),
        data={"username": username, "password": password},
    )
    return r.status_code


async def _lock_then_expire(worker_db, c: AsyncClient, username: str) -> None:
    """Five wrong sign-ins lock the account; then its lock is moved into the past."""
    for _ in range(5):
        assert await _post(c, username, WRONG) == 401
    user = await _stored(worker_db, username)
    assert user.is_locked, "harness: five wrong sign-ins locked the account"
    async with worker_db() as s:
        await s.execute(
            update(User)
            .where(User.username == username)
            .values(locked_until=utc_now() - timedelta(seconds=1))
        )
        await s.commit()
    assert not (await _stored(worker_db, username)).is_locked


async def test_one_wrong_guess_after_a_lock_ran_out_does_not_lock_again(
    worker_db, auth_on
) -> None:
    """FINDING: once a lock has run out the account should have its full budget
    again; one wrong guess must not lock it for another lock period."""
    username = "va6-relock"
    await _seed(worker_db, username)
    async with _client() as c:
        await _lock_then_expire(worker_db, c, username)
        assert await _post(c, username, WRONG) == 401
    user = await _stored(worker_db, username)
    assert not user.is_locked, (
        "one wrong guess after the lock ran out locked the account again "
        f"(failed_login_attempts={user.failed_login_attempts}, "
        f"locked_until={user.locked_until})"
    )


async def test_control_one_wrong_guess_on_a_fresh_account_does_not_lock(
    worker_db, auth_on
) -> None:
    username = "va6-fresh"
    await _seed(worker_db, username)
    async with _client() as c:
        assert await _post(c, username, WRONG) == 401
    user = await _stored(worker_db, username)
    assert user.failed_login_attempts == 1
    assert not user.is_locked


async def test_control_the_right_password_after_expiry_signs_in_and_resets(
    worker_db, auth_on
) -> None:
    username = "va6-success"
    await _seed(worker_db, username)
    async with _client() as c:
        await _lock_then_expire(worker_db, c, username)
        assert await _post(c, username, RIGHT) in (200, 302, 303)
    user = await _stored(worker_db, username)
    assert user.failed_login_attempts == 0
    assert user.locked_until is None


async def test_control_an_admin_unlock_resets_the_count(worker_db, auth_on) -> None:
    username = "va6-unlock"
    await _seed(worker_db, username)
    async with _client() as c:
        for _ in range(5):
            assert await _post(c, username, WRONG) == 401
    uid = (await _stored(worker_db, username)).id
    async with worker_db() as s:
        await UserCoreService().unlock_user(s, uid, actor_id=await an_admin(s))
        await s.commit()
    user = await _stored(worker_db, username)
    assert user.failed_login_attempts == 0
    assert not user.is_locked
