"""A browser signed in as a user of a role."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.core.config import settings
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.factories import make_user


@asynccontextmanager
async def web_client_as(db: AsyncSession, role: str) -> AsyncIterator[AsyncClient]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"HX-Request": "true"},
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, token)
        yield client
