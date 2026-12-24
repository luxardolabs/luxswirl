"""A status page address holding text no column can store names no page."""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("path", ["/status/%00", "/status/%00/partial"])
async def test_a_nul_in_the_slug_is_not_found(db: AsyncSession, path: str) -> None:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        assert (await c.get(path)).status_code == 404
