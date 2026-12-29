"""A request whose session ends while it runs is answered as signed out, and writes
nothing.

A password change or reset deletes the user's sessions. A request already past its own
sign-in check then found no session row to stamp as it committed: nothing was written,
but the answer was a 500. A form held open by a slow body is the plain case: its writes
come after the session has ended.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.session_crud import SessionCRUD
from app.main import app, stale_row_handler
from app.models.notification_provider_model import NotificationProvider
from app.models.user_model import User
from app.services.core.auth_core_service import AuthCoreService
from fastapi import Request
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.orm.exc import StaleDataError

pytestmark = pytest.mark.integration

RIGHT = "TestPass123!"
NEW = "Br4nd-New!Pass-xyz"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture(autouse=True)
def signed_in_only(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _user(worker_db: Any) -> UUID:
    async with worker_db() as s:
        user = make_user(username=f"ended-{uuid4().hex[:8]}", role="editor")
        s.add(user)
        await s.commit()
        return user.id


async def _signed_in(worker_db: Any, user_id: UUID) -> AsyncClient:
    async with worker_db() as s:
        _, token = await AuthCoreService().create_session(s, user_id)
        await s.commit()
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
        cookies={settings.security.session_cookie_name: token},
    )


async def _end_sessions(worker_db: Any, user_id: UUID) -> None:
    async with worker_db() as s:
        await SessionCRUD.delete_active_for_user(s, user_id)
        await s.commit()


async def _create_held_open(
    worker_db: Any,
    client: AsyncClient,
    name: str,
    meanwhile: Callable[[], Awaitable[None]],
    **headers: str,
) -> Response:
    """Send the new-provider form, its last bytes once `meanwhile` has run."""
    body = urlencode(
        {
            "friendly_name": name,
            "provider_type": "webhook",
            "config_post_url": "https://93.184.216.34/hook",
        }
    ).encode()

    async def held() -> AsyncIterator[bytes]:
        yield body[:5]
        # The rest is asked for only past the sign-in check: the route reads its
        # form itself.
        await meanwhile()
        yield body[5:]

    return await client.post(
        app.url_path_for("notification_providers.create"),
        content=held(),
        headers={**FORM, **headers},
    )


async def _made(worker_db: Any, name: str) -> int:
    async with worker_db() as s:
        found = await s.scalar(
            select(func.count())
            .select_from(NotificationProvider)
            .where(NotificationProvider.friendly_name == name)
        )
    return found or 0


async def test_a_form_held_open_past_its_session_is_signed_out_and_writes_nothing(
    worker_db: Any,
) -> None:
    user_id = await _user(worker_db)
    login = app.url_path_for("auth.login_page")

    async def nothing() -> None:
        return None

    async def ended() -> None:
        await _end_sessions(worker_db, user_id)

    async with await _signed_in(worker_db, user_id) as client:
        control = await _create_held_open(worker_db, client, "kept", nothing)
        page = await _create_held_open(worker_db, client, "held", ended)
    async with await _signed_in(worker_db, user_id) as client:
        fragment = await _create_held_open(
            worker_db, client, "held", ended, **{"HX-Request": "true"}
        )

    assert (control.status_code, await _made(worker_db, "kept")) == (200, 1)
    assert await _made(worker_db, "held") == 0
    assert page.status_code == 303, page.text
    assert page.headers["location"].startswith(login)
    assert fragment.status_code == 204, fragment.text
    assert fragment.headers["HX-Redirect"].startswith(login)


async def test_a_user_disabled_with_the_session_ended_writes_nothing(
    worker_db: Any,
) -> None:
    user_id = await _user(worker_db)

    async def disabled() -> None:
        async with worker_db() as s:
            await s.execute(
                update(User).where(User.id == user_id).values(is_active=False)
            )
            await SessionCRUD.delete_active_for_user(s, user_id)
            await s.commit()

    async with await _signed_in(worker_db, user_id) as client:
        answer = await _create_held_open(worker_db, client, "held", disabled)

    assert (answer.status_code, await _made(worker_db, "held")) == (303, 0)


async def test_two_sessions_changing_the_password_at_once(worker_db: Any) -> None:
    """One wins; the other's session ended meanwhile, so it is signed out, never a
    500, and the password is the winner's."""
    user_id = await _user(worker_db)
    path = app.url_path_for("profile.change_password")

    async def change(client: AsyncClient, current: str) -> int:
        answer = await client.post(
            path,
            data={
                "current_password": current,
                "new_password": NEW,
                "confirm_password": NEW,
            },
        )
        return answer.status_code

    async with (
        await _signed_in(worker_db, user_id) as owner,
        await _signed_in(worker_db, user_id) as other,
    ):
        codes = await asyncio.gather(change(owner, RIGHT), change(other, "wrong"))

    assert codes[0] < 400, codes
    # Refused as wrong when it was judged first; signed out when the change was.
    assert codes[1] in (303, 400), codes
    async with worker_db() as s:
        stored = await s.scalar(select(User.password_hash).where(User.id == user_id))
    assert AuthCoreService.verify_password(NEW, stored)


async def test_another_row_gone_stays_a_server_error(worker_db: Any) -> None:
    """Only the request's own session reads as signed out: any other row gone from
    under a write is still unexpected."""
    user_id = await _user(worker_db)
    async with await _signed_in(worker_db, user_id) as client:
        name = settings.security.session_cookie_name
        cookie = f"{name}={client.cookies[name]}"
    request = Request(
        {
            "type": "http",
            "app": app,
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [(b"cookie", cookie.encode())],
        }
    )

    kept = await stale_row_handler(request, StaleDataError("another row"))
    await _end_sessions(worker_db, user_id)
    ended = await stale_row_handler(request, StaleDataError("its session"))

    assert (kept.status_code, ended.status_code) == (500, 303)
