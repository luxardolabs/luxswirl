"""The check panel's status bar draws a minute with no result grey, and drawing it
writes no log line."""

from __future__ import annotations

import logging
import re
from datetime import timedelta

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_BAR = re.compile(r'data-bar="(\w+)" title="(\d+)m ago - ([^"]*)"')


async def test_a_minute_with_no_result_is_grey(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    agent, user = make_agent(), make_user(role="viewer")
    db.add_all([agent, user])
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    now = utc_now()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=success,
            timestamp=now - timedelta(minutes=minutes, seconds=1),
        )
        for minutes, success in ((3, True), (10, False))
    )
    _, token = await AuthCoreService().create_session(db, user.id)
    await db.flush()

    caplog.set_level(logging.INFO)
    caplog.clear()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        cookies={settings.security.session_cookie_name: token},
    ) as client:
        page = await client.get(f"/check/{check.id}")

    assert page.status_code == 200, page.text
    drawn = {int(ago): (state, says) for state, ago, says in _BAR.findall(page.text)}
    assert len(drawn) == 30
    assert {ago for ago, (_, says) in drawn.items() if says != "No data"} == {3, 10}
    assert {ago: state for ago, (state, _) in drawn.items() if state != "unknown"} == {
        3: "up",
        10: "down",
    }
    said = [r.name for r in caplog.records if "check_detail" in r.name]
    assert not said, said
