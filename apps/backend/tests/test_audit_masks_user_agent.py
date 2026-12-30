"""An audit row keeps what a client calls itself, and no credential it put there."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator

import pytest
from app.main import app
from app.models.api_call_model import ApiCall
from app.models.mcp_tool_call_model import MCPToolCall
from app.schemas.api_activity_schema import ActivityFilters
from app.services.core.api_audit_core_service import ApiAuditCoreService
from app.services.core.mcp_audit_core_service import (
    USER_AGENT_LENGTH,
    USER_AGENT_READ,
    MCPAuditCoreService,
    storable_user_agent,
)
from fixtures.mcp_wire import mcp_http, user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

KEYS = {
    "agent key": "luxswirl_ak_" + "a1" * 16,
    "registration key": "luxswirl_rk_" + "b2" * 16,
    "recovery secret": "luxswirl_rs_" + "c3" * 32,
    "heartbeat token": "luxswirl_hb_" + "d4" * 32,
    "metrics token": "luxswirl_metrics_" + "e5" * 24,
    "API token": "lsw_" + "Ab3" * 14 + "x",
}
CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "whoami", "arguments": {}},
}


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as http:
        yield http


@pytest.mark.integration
@pytest.mark.parametrize("kind", KEYS)
async def test_an_mcp_row_keeps_no_key(db: AsyncSession, kind: str) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])
    async with mcp_http() as http:
        response = await http.post(
            "/mcp/",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": f"script/1.0 {KEYS[kind]}",
            },
            json=CALL,
        )

    assert response.status_code == 200
    assert await db.scalar(select(MCPToolCall.user_agent)) == "script/1.0 ***"


@pytest.mark.integration
@pytest.mark.parametrize("kind", KEYS)
async def test_an_admin_api_row_keeps_no_key(
    db: AsyncSession, client: AsyncClient, kind: str
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])

    response = await client.get(
        "/api/v1/admin/me",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": f"script/1.0 {KEYS[kind]}",
        },
    )

    assert response.status_code == 200
    assert await db.scalar(select(ApiCall.user_agent)) == "script/1.0 ***"


@pytest.mark.integration
async def test_a_row_stored_before_is_masked_as_it_is_shown(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, token = await user_with_token(db, "viewer", ["*:read"])
    bearer = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    await client.get("/api/v1/admin/me", headers=bearer)
    async with mcp_http() as http:
        await http.post("/mcp/", headers=bearer, json=CALL)
    stored = f"script {KEYS['agent key']}"
    await db.execute(update(ApiCall).values(user_agent=stored))
    await db.execute(update(MCPToolCall).values(user_agent=stored))

    [api] = await ApiAuditCoreService.list_calls(db, ActivityFilters(days=1), 10)
    [mcp] = await MCPAuditCoreService.list_calls(db, ActivityFilters(days=1), 10)

    assert (api.user_agent, mcp.user_agent) == ("script ***", "script ***")


@pytest.mark.parametrize("kind", KEYS)
@pytest.mark.parametrize("cut", [USER_AGENT_LENGTH, USER_AGENT_READ])
@pytest.mark.parametrize("before", ["x", "x ", KEYS["recovery secret"] + " "])
def test_no_part_of_a_key_across_a_cut_is_kept(
    kind: str, cut: int, before: str
) -> None:
    """Whatever stands before it: a key there is masked to three characters, so what
    follows it moves up into what is kept."""
    key = KEYS[kind]
    for start in range(cut - len(key) - 2, cut + 2):
        whole, rest = divmod(start - 1, len(before))
        agent = f"{before * whole}{'x' * rest} {key} {'y' * 5_000}"
        kept = storable_user_agent(agent)

        assert kept is not None
        assert len(kept) <= USER_AGENT_LENGTH
        # Its first letters alone would be too much.
        assert set(kept) <= set("xy* ") or kept == f"<{len(agent)} characters>"


def test_a_long_name_does_not_hold_the_event_loop() -> None:
    began = time.perf_counter()
    storable_user_agent("a=b " * 750_000)
    assert time.perf_counter() - began < 0.1


def test_a_long_name_with_no_space_in_it_is_kept_by_its_length() -> None:
    assert storable_user_agent("x" * 5_000) == "<5000 characters>"


@pytest.mark.integration
async def test_a_sign_in_s_line_names_the_client_as_a_row_does(
    db: AsyncSession, client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    agent = f"script/1.0 {KEYS['API token']} {'word ' * 6_000}"

    response = await client.post(
        "/login",
        data={"username": "nobody", "password": "wrongwrong"},
        headers={"Origin": "https://test", "User-Agent": agent},
    )

    assert response.status_code == 401
    [named] = [
        vars(record)["user_agent"]
        for record in caplog.records
        if record.getMessage() == "Login attempt for non-existent user"
    ]
    assert len(named) <= USER_AGENT_LENGTH
    assert named == storable_user_agent(agent)


@pytest.mark.parametrize(
    "agent",
    [
        "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
        "Mozilla/5.0 (compatible; bot/2.1; +http://www.example.com/bot.html)",
        "claude-code/2.0.1 (external, cli)",
        "python-httpx/0.28.1",
    ],
)
def test_a_client_s_own_name_is_kept_as_it_is(agent: str) -> None:
    assert storable_user_agent(agent) == agent


def test_no_name_is_none() -> None:
    assert storable_user_agent(None) is None
    assert storable_user_agent("") is None
