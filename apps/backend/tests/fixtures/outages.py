"""Checks that failed at known times, and callers who ask about it.

    async with admin_api(db, "viewer") as api:
        said = await api.get("checks/recurring-outages", days=7)
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.envelope import api_body
from fixtures.factories import make_check_result
from fixtures.mcp_client import make_mcp_token

MINUTE = timedelta(minutes=1)


class AdminApi:
    """One token's calls to the admin API."""

    def __init__(self, http: AsyncClient, token: str) -> None:
        self._http = http
        self._headers = {"Authorization": f"Bearer {token}"}

    async def send(self, method: str, path: str, **request: Any) -> Response:
        return await self._http.request(
            method, f"/api/v1/admin/{path}", headers=self._headers, **request
        )

    async def get(self, path: str, **params: Any) -> Any:
        """What a call answers; the test fails when it is refused."""
        response = await self.send("GET", path, params=params)
        assert response.status_code == 200, response.text
        return api_body(response)


@asynccontextmanager
async def admin_api(
    db: AsyncSession, role: str = "viewer", scopes: list[str] | None = None
) -> AsyncIterator[AdminApi]:
    """A caller of that role, with a token of those scopes (all, by default)."""
    token = (await make_mcp_token(db, role, scopes or ["*"]))[1]
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as http:
        yield AdminApi(http, token)
    limiter.reset()


def outage(
    check: Check, agent: Agent, began: datetime, minutes: int = 5, **failed: Any
) -> list[CheckResult]:
    """A run a minute: one that passed, `minutes` that failed from `began` on, and one
    that passed."""
    return [
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=began + minute * MINUTE,
            success=not 0 <= minute < minutes,
            **(failed if 0 <= minute < minutes else {}),
        )
        for minute in range(-1, minutes + 1)
    ]


def outages(
    check: Check, agent: Agent, starts: Iterable[datetime], minutes: int = 5
) -> list[CheckResult]:
    """One outage from each of `starts`."""
    return [
        result for began in starts for result in outage(check, agent, began, minutes)
    ]


async def keep_results_for(db: AsyncSession, days: int) -> None:
    """Drop the results of older days, as retention does."""
    await db.execute(
        text("SELECT drop_chunks('check_results', CAST(:kept AS interval))"),
        {"kept": timedelta(days=days)},
    )
