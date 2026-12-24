"""A failure stamped by a clock that is off is still drawn in the bars.

A result may be stamped up to five minutes ahead of the server: it is in the
current minute's bar, on the dashboard and in the check panel. A slow clock's
results are drawn on the dashboard when they ran by the server's clock.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.main import app
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.services.views.check_detail_view_service import CheckDetailViewService
from app.services.views.status_view_service import StatusViewService
from fastapi import Request
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _failed(db: AsyncSession, ago: float, behind: int | None = None) -> Check:
    agent = make_agent(clock_behind_seconds=behind)
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=False,
            timestamp=utc_now() - timedelta(seconds=ago),
        )
    )
    await db.flush()
    return check


def _failures(bars: list[dict[str, Any]]) -> list[int]:
    """How many minutes ago each failed bar is."""
    return [bar["minutes_ago"] for bar in bars if bar["success"] is False]


async def _dashboard(db: AsyncSession, check: Check) -> list[int]:
    [row], _ = await StatusViewService.get_all_checks_status(
        db, check_ids=[check.id], include_minute_bars=True
    )
    return _failures(row.minute_bars)


async def _panel(db: AsyncSession, check: Check) -> list[int]:
    request = Request({"type": "http", "app": app, "headers": [], "path": "/"})
    detail = await CheckDetailViewService.get_check_detail(
        db, request, check.id, UserRole.EDITOR
    )
    assert detail is not None
    return _failures(detail["minute_bars"])


async def test_a_failure_stamped_ahead_is_in_the_current_minute(
    db: AsyncSession,
) -> None:
    ahead = await _failed(db, ago=-200)

    assert await _dashboard(db, ahead) == [0]
    assert await _panel(db, ahead) == [0]


async def test_the_dashboard_draws_a_slow_clocks_failure_when_it_ran(
    db: AsyncSession,
) -> None:
    slow = await _failed(db, ago=2400 + 150, behind=2400)
    right = await _failed(db, ago=2400 + 150)

    assert await _dashboard(db, slow) == [2]
    assert await _dashboard(db, right) == []
