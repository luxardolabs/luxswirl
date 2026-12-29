"""A session ends on the server, not just in the browser: at a logout, and at a
sign-in from a browser that still holds one. A copy of its cookie stops working.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import LoginBusyException
from app.core.rate_limit import limiter
from app.db import settle
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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


async def test_a_sign_in_reads_the_configured_cookie(
    client: AsyncClient,
    db: AsyncSession,
    auth_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = await _signed_in(db, "browser")
    monkeypatch.setattr(settings.security, "session_cookie_name", "renamed_session")
    client.cookies.set("renamed_session", held)

    resp = await client.post(
        "/login", data={"username": "browser", "password": "TestPass123!"}
    )

    assert resp.status_code == 302, resp.text
    assert await AuthCoreService().verify_session(db, held) is None


async def _committed(worker_db: async_sessionmaker[AsyncSession]) -> str:
    async with worker_db() as s:
        token = await _signed_in(s, "browser")
        await s.commit()
    return token


async def test_a_sign_in_that_makes_no_session_leaves_the_one_held(
    worker_db: async_sessionmaker[AsyncSession],
    auth_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old session ends in the transaction that makes the new one."""
    held = await _committed(worker_db)

    async def fails(*args: object, **kwargs: object) -> None:
        raise LoginBusyException("no session is made")

    monkeypatch.setattr(AuthCoreService, "create_session", fails)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        cookies={settings.security.session_cookie_name: held},
    ) as browser:
        resp = await browser.post(
            "/login", data={"username": "browser", "password": "TestPass123!"}
        )

    assert resp.status_code == 429
    async with worker_db() as s:
        assert await AuthCoreService().verify_session(s, held) is not None


@pytest.fixture
def sign_in_events() -> Iterator[list[str]]:
    """The sign-in events the app logs, in order."""
    events: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            event = str(getattr(record, "event", ""))
            if event.startswith(("auth.login.", "auth.failure.")):
                events.append(event)

    keep = Keep()
    log = logging.getLogger("luxswirl")
    log.addHandler(keep)
    yield events
    log.removeHandler(keep)


async def test_a_sign_in_waits_for_a_request_on_the_held_session_only_so_long(
    worker_db: async_sessionmaker[AsyncSession],
    auth_on: None,
    monkeypatch: pytest.MonkeyPatch,
    sign_in_events: list[str],
) -> None:
    """Past the wait it is refused as busy, not cut off by the statement timeout,
    and the log says refused: a success is logged once there is a session."""
    monkeypatch.setattr(AuthCoreService, "LOGIN_LOCK_WAIT_MS", 200)
    held = await _committed(worker_db)
    form = {"username": "browser", "password": "TestPass123!"}
    async with (
        worker_db() as running,
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://test",
            cookies={settings.security.session_cookie_name: held},
        ) as browser,
    ):
        session = await AuthCoreService().verify_session(running, held)
        assert session is not None
        await settle(running, session.user_id)  # the row held, as a commit holds it
        busy = await browser.post("/login", data=form)
        await running.commit()
        after = await browser.post("/login", data=form)

    assert busy.status_code == 429, busy.text
    assert after.status_code == 302, after.text
    assert sign_in_events == ["auth.failure.busy", "auth.login.success"]


@pytest.mark.parametrize("before", ["same", "other"])
async def test_a_sign_in_ends_the_session_the_browser_held(
    client: AsyncClient, db: AsyncSession, auth_on: None, before: str
) -> None:
    """Whoever's it was; another browser's session stays, the same user's too."""
    held = await _signed_in(db, "browser")
    elsewhere = await _signed_in(db, "neighbour")
    auth = AuthCoreService()
    holder = await auth.verify_session(db, held)
    assert holder is not None
    _, phone = await auth.create_session(db, holder.user_id)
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
    assert await auth.verify_session(db, held) is None
    assert await auth.verify_session(db, phone) is not None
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
