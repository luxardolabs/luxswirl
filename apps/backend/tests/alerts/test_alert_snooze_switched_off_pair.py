"""A pair switched off cannot be snoozed: the alert does not watch the check."""

from __future__ import annotations

import pytest
from app.main import app
from app.services.core.alert_core_service import AlertCoreService
from fixtures.factories import make_agent, make_alert, make_check
from fixtures.mcp_wire import user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("off", [False, True], ids=["control", "switched off"])
async def test_a_viewers_snooze_of_a_pair(db: AsyncSession, off: bool) -> None:
    agent, alert = make_agent(), make_alert(is_global=True)
    db.add_all([agent, alert])
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    if off:
        await AlertCoreService.sync_check_alerts(db, check.id, [])
        await db.flush()
    _, token = await user_with_token(db, "viewer", ["*:*"])
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        r = await c.post(
            f"/api/v1/admin/alerts/{alert.id}/checks/{check.id}/snooze",
            headers={"Authorization": f"Bearer {token}"},
            json={"minutes": 1440},
        )
    # A pair the alert does not cover is not found, as the core says of it.
    assert r.status_code == (404 if off else 200)
