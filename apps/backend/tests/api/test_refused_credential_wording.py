"""What the admin API and MCP tell a caller whose credential they refuse."""

from __future__ import annotations

import pytest
from app.main import app
from fixtures.mcp_wire import mcp_http
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("headers", "says"),
    [
        ({}, "No API token was sent"),
        ({"Authorization": "Bearer "}, "No API token was sent"),
        ({"Authorization": "lsw_example"}, "not as 'Authorization: Bearer"),
        ({"Authorization": "Basic dTpw"}, "not as 'Authorization: Bearer"),
        ({"Authorization": "Bearer lsw_not-a-real-token-at-all"}, "not accepted"),
        ({"Authorization": "bearer nonsense-value"}, "not accepted"),
        ({"Authorization": "Bearer luxswirl_rk_example"}, "registration key"),
        ({"X-API-Key": "lsw_not-a-real-token-at-all"}, None),
    ],
)
async def test_what_a_refused_credential_is_told(
    db: AsyncSession, headers: dict[str, str], says: str | None
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        admin = await c.get("/api/v1/admin/me", headers=headers)
    async with mcp_http() as http:
        mcp = await http.post("/mcp/", headers=headers, json={})
    assert (admin.status_code, mcp.status_code) == (401, 401)
    for text in (admin.text, mcp.text):
        assert says is None or says in text
        for value in headers.values():
            sent = value.split()
            assert len(sent) < 2 or sent[-1] not in text
