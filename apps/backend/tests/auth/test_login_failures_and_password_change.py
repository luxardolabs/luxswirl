"""Web sign-in: a NUL in the password is refused as any wrong password is, and
a password change ends every session and API token of the user.
"""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.api_token_model import ApiToken
from app.models.session_model import Session
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

pytestmark = pytest.mark.integration

RIGHT = "TestPass123!"
NEW = "Br4nd-New!Pass-xyz"


def _client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    )


async def _seed_signed_in(worker_db, username: str):
    async with worker_db() as s:
        user = make_user(username=username)
        s.add(user)
        await s.commit()
        uid = user.id
    async with worker_db() as s:
        _, token = await AuthCoreService().create_session(s, uid)
        await s.commit()
    return uid, token


@pytest.fixture
def auth_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize("known", [True, False], ids=["known-user", "unknown-user"])
async def test_a_nul_in_the_password_is_refused_like_any_wrong_password(
    worker_db, auth_on, known: bool
) -> None:
    """A NUL byte in the typed password is a wrong password for a known and an
    unknown username alike: 401, never a 500 that would tell them apart."""
    username = "a6-nul-known" if known else "a6-nul-nobody"
    if known:
        async with worker_db() as s:
            s.add(make_user(username=username))
            await s.commit()
    async with _client() as c:
        r = await c.post(
            app.url_path_for("auth.login"),
            data={"username": username, "password": "Test\x00Pass123!"},
        )
    assert r.status_code == 401


async def test_control_change_password_ends_every_session_and_token(
    worker_db, auth_on
) -> None:
    """CONTROL: a successful change ends the user's other sessions and revokes
    their API tokens (the brief's question; this passes)."""
    username = "a6-change"
    uid, token = await _seed_signed_in(worker_db, username)
    async with worker_db() as s:
        _, other = await AuthCoreService().create_session(s, uid)
        await ApiTokenCoreService.create_token(s, uid, ApiTokenCreate(name="a6"))
        await s.commit()
    async with _client() as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        r = await c.post(
            app.url_path_for("auth.change_password"),
            data={
                "current_password": RIGHT,
                "new_password": NEW,
                "confirm_password": NEW,
            },
        )
        assert r.status_code == 200, r.text[:300]
    async with worker_db() as s:
        sessions = await s.scalar(
            select(func.count()).select_from(Session).where(Session.user_id == uid)
        )
        live_tokens = await s.scalar(
            select(func.count())
            .select_from(ApiToken)
            .where(ApiToken.user_id == uid, ApiToken.revoked_at.is_(None))
        )
    assert other
    assert sessions == 0
    assert live_tokens == 0
