"""The agent's compose file: one source for the guide, the admin API and MCP, which
never holds a registration key."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import yaml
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
@pytest.mark.parametrize(
    "name",
    [
        "store-2",
        'a "b" $HOME c: d',
        "x\ny",
        "a\x7fb",
        "a\x85b: c",
        "a\u2028b",
        "a\ufeffb",
        "Zürich 店",
        "shop \U0001f600",
        "a\U000e0001b",
    ],
)
def test_a_name_stays_one_value(name: str) -> None:
    """Compose reads YAML's double quotes, then a dollar as a variable, and two as one."""
    written = _line(
        agent_compose("1", EXAMPLE_SERVER, agent_name=name), "LUXSWIRL_AGENT_ID"
    )
    assert "$" not in written.replace("$$", "")
    assert written.isprintable()
    read = yaml.safe_load(agent_compose("1", EXAMPLE_SERVER, agent_name=name))
    environment = read["services"]["luxswirl_agent"]["environment"]
    assert environment["LUXSWIRL_AGENT_ID"].replace("$$", "$") == name


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "swirl.example.com",
        "https://swirl.example.com/luxswirl",
        "https://user:hunter2@swirl.example.com",
        'https://a"\n  evil: yes',
        "ftp://swirl.example.com",
        "postgres://db.example.com",
        "mysql://10.0.0.5",
        "mariadb://a.example.com:9000",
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


@pytest.mark.integration
async def test_the_port_the_front_passes_on_is_named(
    db: AsyncSession, client: AsyncClient
) -> None:
    """nginx/luxswirl.conf.example sends the host with the port a client asked for. A
    front that leaves it out (a site changed by hand, a proxy of one's own) cannot be
    told from one at 443, so the answer says what it assumes."""
    _, token = await make_mcp_token(db, "viewer", ["agents:read"])
    name = settings.allowed_hosts[0]

    async def told(host: str, **query: str) -> dict[str, Any]:
        answer = await client.get(
            "/api/v1/admin/agents/install",
            params=query,
            headers={"Authorization": f"Bearer {token}", "Host": host},
        )
        assert answer.status_code == 200, answer.text
        body: dict[str, Any] = api_body(answer)
        return body

    with_port = await told(f"{name}:9000")
    assert with_port["server_url"] == f"https://{name}:9000"
    assert f'LUXSWIRL_SERVER_URL: "https://{name}:9000"' in with_port["compose"]
    assert not [w for w in with_port["warnings"] if "port 443" in w]

    without = await told(name)
    assert without["server_url"] == f"https://{name}"
    (said,) = [w for w in without["warnings"] if "port 443" in w]
    assert "server_url" in said

    named = await told(name, server_url=f"https://{name}:9000")
    assert named["server_url"] == f"https://{name}:9000"
    assert not [w for w in named["warnings"] if "port 443" in w]


@pytest.mark.integration
@pytest.mark.parametrize("blank", ["", "  "])
async def test_a_blank_address_is_none_given(
    db: AsyncSession, client: AsyncClient, blank: str
) -> None:
    _, token = await make_mcp_token(db, "viewer", ["agents:read"])
    headers = {"Authorization": f"Bearer {token}"}
    path = "/api/v1/admin/agents/install"

    none = await client.get(path, headers=headers)
    given = await client.get(path, params={"server_url": blank}, headers=headers)
    assert given.status_code == 200, given.text
    assert api_body(given) == api_body(none)
    assert await _install(db, server_url=blank) == await _install(db)
