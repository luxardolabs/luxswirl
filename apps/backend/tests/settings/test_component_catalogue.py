"""The component catalogue renders every macro it registers.

The catalogue is where agents discover the macro library. The new swatches
call each macro with the shape its real page passes, so a broken macro or a
stale sample fails here rather than on the page that uses it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


@pytest.mark.parametrize(
    "rendered",
    [
        "#library-nothing",  # confirm_delete targets it
        "The second click sends it",  # confirm_action
        'id="library-select"',  # select
        'id="library-toggle"',  # toggle
        "choice_cards",  # choice_cards
        'id="showcase-copy-value"',  # copy_box
        "Go to page 3",  # pagination_controls
        "One heartbeat",  # steps, step
        "Monitor All Web (2)",  # scan_action
        "Drag to reorder",  # drag_handle
        "Missed Intervals",  # trigger_fields
        "New Registration Key",  # panel_header
        "api-health",  # status_row_compressed
        "No history data available",  # latency_chart, empty state
        "Email, webhook and Home Assistant providers",  # settings_category_card
    ],
)
async def test_each_swatch_renders(client: AsyncClient, rendered: str) -> None:
    resp = await client.get("/settings/components")

    assert resp.status_code == 200, resp.text[:500]
    assert rendered in resp.text
