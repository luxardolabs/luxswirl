"""A browser that signs in is given the admin bootstrap's device cookie, and the
sign-in hands that cookie back to the core, so the account's own browser is a
trusted client (the device-cookie protocol). Every password set (a change, an
admin's reset) stamps `devices_valid_after`, so a cookie issued before it is no
longer trusted. The cookie is signed under a key derived from the server's
field-encryption key, so device cookies are on wherever the server runs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.services.core import admin_bootstrap_core_service as core_module
from app.services.core.admin_bootstrap_core_service import (
    DEVICE_COOKIE_NAME,
    AdminBootstrapCoreService,
)
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PASSWORD = "TestPass123!"
NEW_PASSWORD = "NewPass456!xyz"


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url=f"https://{settings.allowed_hosts[0]}",
        ) as c:
            yield c
    finally:
        limiter.reset()


def _device_set_cookie(headers: Any) -> str:
    return next(
        (
            v
            for v in headers.get_list("set-cookie")
            if v.startswith(f"{DEVICE_COOKIE_NAME}=")
        ),
        "",
    )


def test_device_cookies_are_on_under_the_server_secret() -> None:
    user = make_user()
    assert AdminBootstrapCoreService().device_cookie(user)


@pytest.mark.parametrize("must_change", [False, True])
async def test_a_web_sign_in_sets_the_device_cookie(
    client: AsyncClient, db: AsyncSession, must_change: bool
) -> None:
    user = make_user(must_change_password=must_change)
    db.add(user)
    await db.flush()

    r = await client.post(
        "/login", data={"username": user.username, "password": PASSWORD}
    )

    assert r.status_code == 302
    cookie = _device_set_cookie(r.headers)
    assert cookie, r.headers.get_list("set-cookie")
    flags = cookie.lower()
    assert "secure" in flags and "httponly" in flags and "path=/" in flags
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    assert core_module._device_nonce(value, user.id, user.devices_valid_after)


async def test_a_failed_sign_in_sets_no_device_cookie(
    client: AsyncClient, db: AsyncSession
) -> None:
    user = make_user()
    db.add(user)
    await db.flush()

    r = await client.post("/login", data={"username": user.username, "password": "x"})

    assert r.status_code == 401
    assert not _device_set_cookie(r.headers)


async def test_the_sign_in_hands_the_request_device_cookie_to_the_core(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    seen: list[object] = []
    real = AdminBootstrapCoreService.sign_in

    async def spy(self: AdminBootstrapCoreService, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("device", "absent"))
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(AdminBootstrapCoreService, "sign_in", spy)
    client.cookies.set(DEVICE_COOKIE_NAME, "held-by-this-browser")

    await client.post("/login", data={"username": user.username, "password": PASSWORD})

    assert seen == ["held-by-this-browser"]


async def test_a_password_change_revokes_the_device_cookies(db: AsyncSession) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    cookie = AdminBootstrapCoreService().device_cookie(user)
    assert core_module._device_nonce(cookie, user.id, user.devices_valid_after)

    await AuthCoreService().change_password(db, user.id, PASSWORD, NEW_PASSWORD)

    assert user.devices_valid_after is not None
    assert core_module._device_nonce(cookie, user.id, user.devices_valid_after) is None


async def test_an_admin_reset_revokes_the_device_cookies(db: AsyncSession) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    cookie = AdminBootstrapCoreService().device_cookie(user)

    await AuthCoreService().reset_password(db, user.id, NEW_PASSWORD)

    assert user.devices_valid_after is not None
    assert core_module._device_nonce(cookie, user.id, user.devices_valid_after) is None


async def test_a_cookie_minted_after_the_change_is_trusted(db: AsyncSession) -> None:
    user = make_user()
    db.add(user)
    await db.flush()
    await AuthCoreService().change_password(db, user.id, PASSWORD, NEW_PASSWORD)

    cookie = AdminBootstrapCoreService().device_cookie(user)

    assert core_module._device_nonce(cookie, user.id, user.devices_valid_after)
