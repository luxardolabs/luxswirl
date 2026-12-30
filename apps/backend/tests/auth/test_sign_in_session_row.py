"""What a client sends never keeps the right password from signing in: the
session row's User-Agent and address are cut to what their columns hold."""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.session_model import Session
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("length", "kept"),
    [(100, "M" * 100), (501, "M" * 256), (5000, "<5000 characters>")],
    ids=["short", "past the column", "past what is read"],
)
async def test_the_right_password_signs_in_whatever_the_user_agent(
    db: AsyncSession, length: int, kept: str
) -> None:
    limiter.reset()
    user = make_user()
    db.add(user)
    await db.flush()

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        response = await client.post(
            "/login",
            data={"username": user.username, "password": "TestPass123!"},
            headers={"User-Agent": "M" * length},
        )
    limiter.reset()

    assert response.status_code == 302
    row = (await db.scalars(select(Session).where(Session.user_id == user.id))).one()
    # As an API or MCP call's audit row keeps it.
    assert row.user_agent == kept


async def test_a_session_keeps_an_address_or_none(db: AsyncSession) -> None:
    user = make_user()
    db.add(user)
    await db.flush()

    for sent, kept in (("203.0.113.9", "203.0.113.9"), ("x" * 80, None)):
        session, _ = await AuthCoreService().create_session(
            db, user.id, ip_address=sent
        )
        assert session.ip_address == kept
