"""The agent's compose file: one source for the guide, the admin API and MCP, which
never holds a registration key."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from app.core.agent_install import (
    EXAMPLE_SERVER,
    KEY_PLACEHOLDER,
    agent_compose,
    server_address,
)
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from fixtures.envelope import api_body
from fixtures.mcp_client import BASE_URL, make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

ROOT = Path(__file__).resolve().parents[4]


def _line(compose: str, key: str) -> str:
    """The value of the one line of the file that sets `key`, as it is written."""
    (found,) = [
        line.strip().removeprefix(f"{key}: ")
        for line in compose.splitlines()
        if line.strip().startswith(f"{key}: ")
    ]
    return found


@pytest.mark.unit
def test_the_guide_shows_this_very_file() -> None:
    release = (ROOT / "VERSION").read_text().strip()
    block = f"```yaml\n{agent_compose(release, EXAMPLE_SERVER)}```\n"
    assert block in (ROOT / "docs/deployment/agent.md").read_text()


@pytest.mark.unit
def test_the_file_holds_what_an_agent_needs() -> None:
    compose = agent_compose("1.2.3", "https://swirl.example.com")
    assert _line(compose, "image") == "ghcr.io/luxardolabs/luxswirl-agent:1.2.3"
    assert _line(compose, "network_mode").startswith("host")
    assert "- agent_data:/app/data" in compose
    assert _line(compose, "LUXSWIRL_SERVER_URL") == '"https://swirl.example.com"'
    assert _line(compose, "LUXSWIRL_AUTH_KEY") == f'"{KEY_PLACEHOLDER}"'
    assert "\n      LUXSWIRL_AGENT_ID" not in compose


@pytest.mark.unit
@pytest.mark.parametrize("name", ["store-2", 'a "b" $HOME c: d', "x\ny"])
def test_a_name_stays_one_value(name: str) -> None:
    """Compose reads YAML's double quotes, then a dollar as a variable, and two as one."""
    written = _line(
        agent_compose("1", EXAMPLE_SERVER, agent_name=name), "LUXSWIRL_AGENT_ID"
    )
    assert "$" not in written.replace("$$", "")
    assert json.loads(written).replace("$$", "$") == name


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "swirl.example.com",
        "https://swirl.example.com/luxswirl",
        "https://user:hunter2@swirl.example.com",
        'https://a"\n  evil: yes',
        "ftp://swirl.example.com",
    ],
)
def test_what_is_no_servers_address_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="server's address alone") as refused:
        server_address(text)
    assert "hunter2" not in str(refused.value)


async def _install(db: AsyncSession, **arguments: Any) -> dict[str, Any]:
    _, token = await make_mcp_token(db, "viewer", ["agents:read"])
    async with mcp_client(token) as mcp:
        told: dict[str, Any] = await mcp.call("get_agent_install", arguments)
    return told


@pytest.mark.integration
async def test_it_names_the_address_the_call_came_to(db: AsyncSession) -> None:
    told = await _install(db)
    assert told["server_url"] == BASE_URL
    assert f'LUXSWIRL_SERVER_URL: "{BASE_URL}"' in told["compose"]
    assert told["image"].endswith(f":{settings.app_version}")
    assert told["key_variable"] == "LUXSWIRL_AUTH_KEY"
    assert "address this call was made to" in told["warnings"][0]


@pytest.mark.integration
async def test_another_address_and_a_name(db: AsyncSession) -> None:
    told = await _install(db, server_url="http://203.0.113.7:9000/", agent_name="shop")
    assert told["server_url"] == "http://203.0.113.7:9000"
    assert 'LUXSWIRL_AGENT_ID: "shop"' in told["compose"]
    assert [w for w in told["warnings"] if "does not start" in w]

    inside = await _install(db, server_url="http://10.0.0.5:9000")
    assert inside["warnings"] == []


@pytest.mark.integration
async def test_a_bad_address_is_refused(db: AsyncSession) -> None:
    _, token = await make_mcp_token(db, "viewer", ["agents:read"])
    async with mcp_client(token) as mcp:
        refused = await mcp.refused(
            "get_agent_install", {"server_url": "https://a.example/x"}
        )
    assert "server's address alone" in refused


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


@pytest.mark.integration
async def test_the_admin_api_gives_the_same_file(
    db: AsyncSession, client: AsyncClient
) -> None:
    _, token = await make_mcp_token(db, "viewer", ["agents:read"])
    headers = {"Authorization": f"Bearer {token}"}
    path = "/api/v1/admin/agents/install"
    query = {"server_url": "https://swirl.example.com", "agent_name": "shop"}

    answer = await client.get(path, params=query, headers=headers)
    assert answer.status_code == 200, answer.text
    assert api_body(answer) == await _install(db, **query)

    refused = await client.get(path, params={"server_url": "x"}, headers=headers)
    assert refused.status_code == 422
