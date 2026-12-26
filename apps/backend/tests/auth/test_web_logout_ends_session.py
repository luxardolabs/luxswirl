"""A session ends on the server, not just in the browser: at a logout, and at a
sign-in from a browser that still holds one. A copy of its cookie stops working.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        yield c


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_logout_deletes_the_session_it_was_called_with(
    client: AsyncClient, db: AsyncSession, method: str
) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    auth = AuthCoreService()
    _, token = await auth.create_session(db, user.id)
    assert await auth.verify_session(db, token) is not None

    client.cookies.set(settings.security.session_cookie_name, token)
    resp = await client.request(method, "/logout")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/login"
    assert await auth.verify_session(db, token) is None


@pytest.fixture
def auth_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _signed_in(db: AsyncSession, username: str) -> str:
    """A user with a session, and that session's token."""
    user = make_user(username=username)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    return token


@pytest.mark.parametrize("before", ["same", "other"])
async def test_a_sign_in_ends_the_session_the_browser_held(
    client: AsyncClient, db: AsyncSession, auth_on: None, before: str
) -> None:
    """Whoever's it was; another browser's session stays."""
    held = await _signed_in(db, "browser")
    elsewhere = await _signed_in(db, "neighbour")
    cookie = settings.security.session_cookie_name
    client.cookies.set(cookie, held)

    resp = await client.post(
        "/login",
        data={
            "username": "browser" if before == "same" else "neighbour",
            "password": "TestPass123!",
        },
    )

    assert resp.status_code == 302, resp.text
    auth = AuthCoreService()
    assert await auth.verify_session(db, held) is None
    assert await auth.verify_session(db, elsewhere) is not None
    fresh = resp.cookies[cookie]
    assert fresh != held
    assert await auth.verify_session(db, fresh) is not None


async def test_a_failed_sign_in_leaves_the_session_the_browser_held(
    client: AsyncClient, db: AsyncSession, auth_on: None
) -> None:
    held = await _signed_in(db, "browser")
    client.cookies.set(settings.security.session_cookie_name, held)

    resp = await client.post(
        "/login", data={"username": "browser", "password": "Wrong-Pass-1"}
    )

    assert resp.status_code == 401
    assert await AuthCoreService().verify_session(db, held) is not None


async def test_a_sign_in_with_a_cookie_no_session_has_signs_in(
    client: AsyncClient, db: AsyncSession, auth_on: None
) -> None:
    await _signed_in(db, "browser")
    client.cookies.set(settings.security.session_cookie_name, "no-such-session")

    resp = await client.post(
        "/login", data={"username": "browser", "password": "TestPass123!"}
    )

    assert resp.status_code == 302, resp.text
