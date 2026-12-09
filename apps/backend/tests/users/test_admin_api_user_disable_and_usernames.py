"""Users on the admin API: disabling an account ends its sessions and API
tokens, so enabling it again hands none of them back; and a username that
reads as a taken one (it differs only in case, or uses lookalike letters from
another script) is refused.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

USERS = "/api/v1/admin/users"
GOOD_PASSWORD = "Correct-Horse-9"


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    await SettingsCoreService.ensure_default_settings(db)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _user(
    db: AsyncSession, role: str, **overrides: object
) -> tuple[UUID, dict[str, str]]:
    user = make_user(role=role, **overrides)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return user.id, {"Authorization": f"Bearer {plaintext}"}


# ── Disable, then re-enable ─────────────────────────────────────────────────


async def test_control_a_live_user_s_session_and_token_work(
    db: AsyncSession, client: AsyncClient
) -> None:
    target_id, target_token = await _user(db, "editor")
    auth = AuthCoreService()
    _, session_token = await auth.create_session(db, target_id)

    assert await auth.verify_session(db, session_token) is not None
    assert (
        await client.get("/api/v1/admin/me", headers=target_token)
    ).status_code == 200


async def test_disabling_a_user_ends_their_sessions_and_tokens(
    db: AsyncSession, client: AsyncClient
) -> None:
    """An admin disables a compromised account, later enables it again: the
    session and token the attacker held must not come back with it."""
    _, admin = await _user(db, "admin")
    target_id, target_token = await _user(db, "editor")
    auth = AuthCoreService()
    _, session_token = await auth.create_session(db, target_id)
    assert await auth.verify_session(db, session_token) is not None

    off = await client.patch(
        f"{USERS}/{target_id}", json={"is_active": False}, headers=admin
    )
    assert off.status_code == 200, off.text
    on = await client.patch(
        f"{USERS}/{target_id}", json={"is_active": True}, headers=admin
    )
    assert on.status_code == 200, on.text

    db.expire_all()
    assert await auth.verify_session(db, session_token) is None
    me = await client.get("/api/v1/admin/me", headers=target_token)
    assert me.status_code == 401, me.text


async def test_disabling_a_user_ends_their_api_tokens(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, admin = await _user(db, "admin")
    target_id, target_token = await _user(db, "editor")

    for active in (False, True):
        resp = await client.patch(
            f"{USERS}/{target_id}", json={"is_active": active}, headers=admin
        )
        assert resp.status_code == 200, resp.text

    me = await client.get("/api/v1/admin/me", headers=target_token)
    assert me.status_code == 401, me.text


# ── Usernames that read as another's ───────────────────────────────────────


async def test_control_an_exact_duplicate_username_is_a_409(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, admin = await _user(db, "admin")
    db.add(make_user(role="viewer", username="carol.ops"))
    await db.flush()

    resp = await client.post(
        USERS,
        json={"username": "carol.ops", "password": GOOD_PASSWORD},
        headers=admin,
    )

    assert resp.status_code == 409, resp.text


@pytest.mark.parametrize(
    "lookalike",
    [
        "Carol.Ops",  # case only
        "сarol.ops",  # Cyrillic es for the Latin c
        "ｃarol.ops",  # fullwidth c
    ],
)
async def test_a_username_that_reads_as_an_existing_one_is_refused(
    db: AsyncSession, client: AsyncClient, lookalike: str
) -> None:
    _, admin = await _user(db, "admin")
    db.add(make_user(role="admin", username="carol.ops"))
    await db.flush()

    resp = await client.post(
        USERS,
        json={"username": lookalike, "password": GOOD_PASSWORD},
        headers=admin,
    )

    assert resp.status_code in (409, 422), resp.text
