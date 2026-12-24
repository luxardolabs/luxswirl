"""The web UI's user management (/settings/users): a viewer or editor reaches
no route, a role change or a disable ends the user's sessions and API
tokens, and a username differing only in case from a taken one is refused.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PASSWORD = "Fresh-Harbor-Lantern-93!"


async def _browser(db: AsyncSession, role: str) -> tuple[AsyncClient, User]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    host = settings.allowed_hosts[0]
    client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{host}",
        headers={"Origin": f"https://{host}"},
    )
    client.cookies.set(settings.security.session_cookie_name, token)
    return client, user


@pytest_asyncio.fixture
async def admin(
    db: AsyncSession, monkeypatch
) -> AsyncIterator[tuple[AsyncClient, User]]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    client, user = await _browser(db, "admin")
    async with client:
        yield client, user
    limiter.reset()


def _routes(target: UUID) -> list[tuple[str, str, dict[str, str]]]:
    return [
        ("GET", "/settings/users", {}),
        ("GET", "/settings/users/partials/table", {}),
        ("GET", "/settings/users/create-form", {}),
        ("GET", f"/settings/users/{target}/edit-form", {}),
        (
            "POST",
            "/settings/users/create",
            {"username": "sneaky", "password": PASSWORD, "role": "admin"},
        ),
        ("POST", f"/settings/users/{target}/update", {"role": "viewer"}),
        ("POST", f"/settings/users/{target}/delete", {}),
        (
            "POST",
            f"/settings/users/{target}/reset-password",
            {"new_password": PASSWORD},
        ),
        ("POST", f"/settings/users/{target}/unlock", {}),
    ]


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_control_no_route_answers_a_non_admin(
    db: AsyncSession, monkeypatch, role: str
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    target = make_user(role="admin")
    db.add(target)
    await db.flush()
    client, _ = await _browser(db, role)
    async with client:
        for method, path, data in _routes(target.id):
            resp = await client.request(method, path, data=data or None)
            sent_home = 307 if method == "GET" else 303
            assert resp.status_code == sent_home, (method, path, resp.status_code)
            assert "admin_required" in resp.headers["location"], (method, path)
    await db.refresh(target)
    assert target.role == "admin" and target.is_active
    assert (
        await db.execute(select(User).where(User.username == "sneaky"))
    ).scalar_one_or_none() is None
    limiter.reset()


async def test_control_a_role_change_ends_the_users_sessions(
    db: AsyncSession, admin
) -> None:
    client, _ = admin
    victim = make_user(role="editor")
    db.add(victim)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, victim.id)
    assert await AuthCoreService().verify_session(db, token) is not None

    resp = await client.post(
        f"/settings/users/{victim.id}/update",
        data={"role": "viewer", "is_active": "true"},
    )
    assert resp.status_code == 200, resp.text

    assert await AuthCoreService().verify_session(db, token) is None


async def test_a_disable_ends_the_users_sessions(db: AsyncSession, admin) -> None:
    """An admin disables an account (say, a stolen laptop), then enables it
    again. A session from before the disable must not come back with it: the
    disable is the moment the admin cut that browser off."""
    client, _ = admin
    victim = make_user(role="editor")
    db.add(victim)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, victim.id)
    assert await AuthCoreService().verify_session(db, token) is not None

    # The edit form omits the unchecked "Account is active" box: a disable.
    resp = await client.post(
        f"/settings/users/{victim.id}/update", data={"role": "editor"}
    )
    assert resp.status_code == 200, resp.text
    await db.refresh(victim)
    assert victim.is_active is False

    resp = await client.post(
        f"/settings/users/{victim.id}/update",
        data={"role": "editor", "is_active": "true"},
    )
    assert resp.status_code == 200, resp.text
    await db.refresh(victim)
    assert victim.is_active is True

    assert await AuthCoreService().verify_session(db, token) is None, (
        "a session from before the disable works again after the re-enable"
    )


async def test_a_disable_ends_the_users_api_tokens(db: AsyncSession, admin) -> None:
    """The same for the user's lsw_ tokens: a reset ends them, a disable does not."""
    client, _ = admin
    victim = make_user(role="editor")
    db.add(victim)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, victim.id, ApiTokenCreate(name="laptop", scopes=["*"])
    )
    assert await ApiTokenCoreService.authenticate(db, plaintext) is not None

    await client.post(f"/settings/users/{victim.id}/update", data={"role": "editor"})
    await client.post(
        f"/settings/users/{victim.id}/update",
        data={"role": "editor", "is_active": "true"},
    )

    assert await ApiTokenCoreService.authenticate(db, plaintext) is None, (
        "an API token from before the disable works again after the re-enable"
    )


async def test_control_a_taken_username_is_refused(db: AsyncSession, admin) -> None:
    client, _ = admin
    for _ in range(2):
        await client.post(
            "/settings/users/create",
            data={"username": "casey", "password": PASSWORD, "role": "viewer"},
        )
    count = (
        await db.execute(select(func.count()).where(User.username == "casey"))
    ).scalar_one()
    assert count == 1


async def test_a_username_differing_only_in_case_is_refused(
    db: AsyncSession, admin
) -> None:
    """`Admin2` next to `admin2` reads as the same person in the list, the
    audit rows and the activity page; it must be refused as taken."""
    client, _ = admin
    await client.post(
        "/settings/users/create",
        data={"username": "admin2", "password": PASSWORD, "role": "admin"},
    )
    await client.post(
        "/settings/users/create",
        data={"username": "Admin2", "password": PASSWORD, "role": "viewer"},
    )
    count = (
        await db.execute(
            select(func.count()).where(func.lower(User.username) == "admin2")
        )
    ).scalar_one()
    assert count == 1, "two accounts whose usernames differ only in case"
