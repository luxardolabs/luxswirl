"""Every web list bounds its page number: an offset past the database's integer is a
500, so a page past `MAX_PAGE`, as on the admin API, is refused (422)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from _route_table import iter_routes
from app.core.config import settings
from app.main import app
from app.schemas.admin_page_schema import MAX_PAGE
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PAGED = sorted(
    path
    for route, path in iter_routes(app.routes)
    if not path.startswith("/api/")
    and "GET" in (getattr(route, "methods", None) or ())
    and any(
        param.alias == "page"
        for param in getattr(getattr(route, "dependant", None), "query_params", ())
    )
)


@pytest_asyncio.fixture
async def admin(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    # raise_app_exceptions=False: a 500 is read as a status, not a raised error.
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, token)
        yield client


def test_the_paged_web_lists_are_found() -> None:
    assert {"/agents", "/dashboard", "/jobs", "/notification-logs"} <= set(PAGED)
    assert len(PAGED) >= 9


@pytest.mark.parametrize("path", PAGED)
async def test_a_page_number_is_bounded(admin: AsyncClient, path: str) -> None:
    assert "{" not in path
    last = await admin.get(path, params={"page": MAX_PAGE})
    past = await admin.get(path, params={"page": 10**18})

    assert (last.status_code, past.status_code) == (200, 422)
