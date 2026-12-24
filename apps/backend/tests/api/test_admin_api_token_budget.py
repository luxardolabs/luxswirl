"""One API token's budget covers every admin API request it authenticates.

Counted as the token authenticates, whatever route it names and whatever that
route answers: a refused role, a missing scope or a bad body is a request too. A
request past the budget is a 429 with `Retry-After`, and leaves no audit row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.main import app
from app.models.api_call_model import ApiCall
from fixtures.mcp_wire import token_for, user_with_token
from httpx import ASGITransport, AsyncClient
from limits import RateLimitItemPerMinute, parse_many
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ADMIN = "/api/v1/admin"
BUDGET = 3


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    rate_limit.limiter.reset()
    rate_limit.admin_token_calls.reset()
    monkeypatch.setattr(
        rate_limit.admin_token_calls, "limits", (RateLimitItemPerMinute(BUDGET),)
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def _codes(
    client: AsyncClient, token: str, method: str, path: str, count: int
) -> list[int]:
    return [
        (
            await client.request(
                method,
                f"{ADMIN}{path}",
                headers={"Authorization": f"Bearer {token}"},
                json={} if method == "POST" else None,
            )
        ).status_code
        for _ in range(count)
    ]


@pytest.mark.parametrize(
    ("role", "scopes", "method", "path", "answer"),
    [
        ("admin", ["*"], "GET", "/settings", 200),
        ("viewer", ["*"], "GET", "/settings", 403),
        ("admin", ["checks:read"], "GET", "/settings", 403),
        ("viewer", ["*"], "GET", "/checks?page=x", 422),
        ("editor", ["*"], "POST", "/checks", 422),
        ("viewer", ["*"], "GET", f"/checks/{uuid4()}", 404),
    ],
    ids=["served", "role", "scope", "query", "body", "not-found"],
)
async def test_every_answer_spends_the_budget(
    db: AsyncSession,
    client: AsyncClient,
    role: str,
    scopes: list[str],
    method: str,
    path: str,
    answer: int,
) -> None:
    _, token = await user_with_token(db, role, scopes)

    codes = await _codes(client, token, method, path, BUDGET + 2)

    assert codes == [answer] * BUDGET + [429, 429]
    rows = await db.scalar(select(func.count()).select_from(ApiCall))
    assert rows == BUDGET


async def test_the_budget_is_one_across_routes(
    db: AsyncSession, client: AsyncClient
) -> None:
    user, token = await user_with_token(db, "admin", ["*"])

    assert await _codes(client, token, "GET", "/settings", 2) == [200, 200]
    assert await _codes(client, token, "GET", "/users", 2) == [200, 429]

    over = await client.get(
        f"{ADMIN}/agents", headers={"Authorization": f"Bearer {token}"}
    )
    assert over.status_code == 429
    assert int(over.headers["retry-after"]) >= 1
    # Another token, the same user's, has its own.
    other = await token_for(db, user.id, ["*"])
    assert await _codes(client, other, "GET", "/settings", 1) == [200]


def test_the_budget_is_the_configured_limit() -> None:
    assert rate_limit.admin_token_calls.limits == tuple(
        parse_many(settings.security.admin_api_rate_limit)
    )
