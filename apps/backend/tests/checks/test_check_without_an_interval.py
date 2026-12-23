"""A check with no interval of its own runs every 60 seconds, and reads so.

Any write but the web form's can leave `interval_seconds` unset (the admin API
and MCP, a bulk create, an import of an entry that uses its agent's interval, a
clone of such a check). The API serves it as null; the edit and clone forms, whose
interval is required, show the 60 seconds it runs at.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.schemas.check_schema import CheckCreate
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


@pytest.mark.parametrize("form", ["edit-form", "clone-form"])
async def test_the_forms_show_the_interval_it_runs_at(
    db: AsyncSession, web: AsyncClient, form: str
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = await CheckCoreService.create_check(
        db,
        agent.id,
        CheckCreate(display_name="c", check_type="ping", target="192.0.2.1"),
    )
    assert check.interval_seconds is None

    page = await web.get(f"/checks/{check.id}/{form}")

    assert page.status_code == 200, page.text[:300]
    (field,) = re.findall(r'<input[^>]*name="interval"[^>]*>', page.text)
    assert 'value="60"' in field, field
