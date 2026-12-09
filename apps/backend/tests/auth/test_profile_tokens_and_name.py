"""My Account: a password change revokes the tokens made before it, and the
profile form's full name is a form error past its length, never a 500.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.enum_model import ApiTokenAccess
from app.schemas.auth_schema import CurrentUserDTO
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.views.profile_view_service import ProfileViewService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

pytestmark = pytest.mark.integration

OLD_PASSWORD = "TestPass123!"
NEW_PASSWORD = "Fresh-Harbor-Lantern-93!"


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "app": app,
            "method": "POST",
            "path": "/profile/api-tokens",
            "headers": [],
            "query_string": b"",
        }
    )


@pytest_asyncio.fixture
async def browser(
    db: AsyncSession, monkeypatch
) -> AsyncIterator[tuple[AsyncClient, object]]:
    """A browser signed in as a viewer, with authentication on."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    user = make_user(role="viewer")
    db.add(user)
    await db.flush()
    _, session_token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Origin": f"https://{settings.allowed_hosts[0]}"},
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, session_token)
        yield client, user
    limiter.reset()


async def test_control_a_token_made_before_a_password_change_stops(
    db: AsyncSession,
) -> None:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    dto = CurrentUserDTO.model_validate(user)
    context = await ProfileViewService.create_api_token(
        db, _request(), dto, "stolen", None, ApiTokenAccess.FULL
    )
    plaintext = context["created_token"]
    assert await ApiTokenCoreService.authenticate(db, plaintext) is not None

    await AuthCoreService().change_password(db, user.id, OLD_PASSWORD, NEW_PASSWORD)

    assert await ApiTokenCoreService.authenticate(db, plaintext) is None


async def test_control_a_valid_full_name_is_saved(db: AsyncSession, browser) -> None:
    client, _ = browser
    response = await client.post("/profile/update", data={"full_name": "Ada L"})
    assert response.status_code == 200, response.text


async def test_an_over_long_full_name_is_a_form_error_not_a_500(
    db: AsyncSession, browser
) -> None:
    client, _ = browser
    response = await client.post("/profile/update", data={"full_name": "x" * 300})
    assert response.status_code == 400, (response.status_code, response.text[:300])
