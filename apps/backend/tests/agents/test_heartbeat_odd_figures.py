"""A figure no agent can measure never costs a heartbeat, a page or a list.

A figure that is not finite, or no time or load can be, is kept as none; a count
past its column is stored at the column's edge; an over-long error text is cut.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from fixtures.factories import make_agent, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

INT4_MAX = 2**31 - 1


@pytest_asyncio.fixture
async def client(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c


@pytest_asyncio.fixture
async def agent(db: AsyncSession) -> tuple[UUID, dict[str, str]]:
    row = make_agent(approval_status="pending")
    db.add(row)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, row.id, actor_is_admin=True)
    return row.id, {"Authorization": f"Bearer {key}"}


async def _beat(
    client: AsyncClient, agent: tuple[UUID, dict[str, str]], figures: str
) -> Response:
    """A heartbeat with `figures` as raw JSON, which a client's encoder may not write."""
    base = json.dumps({"agent_id": str(agent[0]), "timestamp": utc_now().isoformat()})
    return await client.post(
        "/api/v1/agent/heartbeat",
        content=f"{base[:-1]}, {figures}}}",
        headers={**agent[1], "Content-Type": "application/json"},
    )


async def _stored(db: AsyncSession, agent_id: UUID) -> Agent:
    row = await db.scalar(
        select(Agent)
        .where(Agent.id == agent_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


def _no_json(name: str) -> None:
    pytest.fail(f"{name} is not JSON")


async def _agent_is_read_everywhere(
    client: AsyncClient, db: AsyncSession, agent_id: UUID
) -> None:
    page = await client.get("/agents")
    assert page.status_code == 200
    _, token = await make_mcp_token(db, "viewer", ["*"])
    async with mcp_client(token) as mcp:
        for tool, arguments in (
            ("list_agents", {}),
            ("get_agent", {"agent_id": str(agent_id)}),
        ):
            result = await mcp.rpc("tools/call", {"name": tool, "arguments": arguments})
            text = result["content"][0]["text"]
            assert result["isError"] is False, text
            json.loads(text, parse_constant=_no_json)


@pytest.mark.parametrize("figure", ["1e999", "-1e999", "NaN", "1e308", "-5"])
async def test_a_figure_that_cannot_be_is_kept_as_none(
    client: AsyncClient,
    db: AsyncSession,
    agent: tuple[UUID, dict[str, str]],
    figure: str,
) -> None:
    beat = await _beat(
        client,
        agent,
        f'"stored_reports_count": 1, "stored_reports_oldest_timestamp": {figure},'
        f' "cpu_percent": {figure}, "fd_usage_percent": {figure}',
    )

    assert beat.status_code == 200, beat.text
    row = await _stored(db, agent[0])
    assert (
        row.stored_reports_oldest_timestamp,
        row.cpu_percent,
        row.fd_usage_percent,
    ) == (None, None, None)
    await _agent_is_read_everywhere(client, db, agent[0])


async def test_a_real_figure_is_kept(
    client: AsyncClient, db: AsyncSession, agent: tuple[UUID, dict[str, str]]
) -> None:
    await _beat(
        client,
        agent,
        '"stored_reports_oldest_timestamp": 1700000000.5, "cpu_percent": 380.5',
    )
    row = await _stored(db, agent[0])
    assert row.stored_reports_oldest_timestamp == 1700000000.5
    assert row.cpu_percent == 380.5


async def test_a_figure_stored_before_the_rule_breaks_no_reader(
    client: AsyncClient, db: AsyncSession
) -> None:
    """A disabled agent's heartbeat is refused, so it never replaces its own."""
    infinite = float("inf")
    row = make_agent(
        approval_status="disabled",
        stored_reports_count=1,
        stored_reports_oldest_timestamp=infinite,
    )
    db.add(row)
    await db.flush()
    db.add(AgentMetric(agent_id=row.id, timestamp=utc_now(), cpu_percent=infinite))
    await db.flush()
    await _agent_is_read_everywhere(client, db, row.id)


COUNTS = [
    "uptime_seconds",
    "checks_total",
    "checks_active",
    "checks_executed_count",
    "checks_succeeded_count",
    "checks_failed_count",
    "memory_mb",
    "queue_depth",
    "queue_max_size",
    "errors_since_last_heartbeat",
    "warnings_since_last_heartbeat",
    "server_unreachable_count",
    "stored_reports_count",
    "dead_letter_count",
    "open_file_descriptors",
    "fd_limit_soft",
    "subprocess_count",
]


async def test_a_count_past_its_column_is_stored_at_its_edge(
    client: AsyncClient, db: AsyncSession, agent: tuple[UUID, dict[str, str]]
) -> None:
    figures = ", ".join(f'"{name}": {INT4_MAX + 1}' for name in COUNTS)

    beat = await _beat(client, agent, figures)

    assert beat.status_code == 200, beat.text
    row = await _stored(db, agent[0])
    metric = await db.scalar(
        select(AgentMetric).where(AgentMetric.agent_id == agent[0])
    )
    assert metric is not None
    assert {
        row.uptime_seconds,
        row.checks_executed_total,
        row.dead_letter_count,
        row.server_unreachable_count,
        metric.memory_mb,
        metric.errors_count,
        metric.subprocess_count,
    } == {INT4_MAX}


async def test_an_over_long_error_is_cut_to_its_column(
    client: AsyncClient, db: AsyncSession, agent: tuple[UUID, dict[str, str]]
) -> None:
    beat = await _beat(client, agent, f'"last_error_message": "{"e" * 1001}"')

    assert beat.status_code == 200, beat.text
    assert (await _stored(db, agent[0])).last_error == "e" * 1000


@pytest.mark.parametrize("address", ["fe80::1%\u202e", "fe80::1%a\nb", "fe80::1%\x00"])
async def test_an_address_holds_no_control_character(
    client: AsyncClient,
    db: AsyncSession,
    agent: tuple[UUID, dict[str, str]],
    address: str,
) -> None:
    beat = await _beat(client, agent, f'"ip_address": {json.dumps(address)}')
    _, key = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="zone"), created_by="tests"
    )
    registration = await client.post(
        "/api/v1/agent/register",
        json={"hostname": "h", "ip_address": address},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert (beat.status_code, registration.status_code) == (422, 422)


async def test_an_address_with_a_zone_is_kept(
    client: AsyncClient, db: AsyncSession, agent: tuple[UUID, dict[str, str]]
) -> None:
    await db.execute(update(Agent).where(Agent.id == agent[0]).values(ip_address=None))
    beat = await _beat(client, agent, '"ip_address": "fe80::1%eth0"')
    assert beat.status_code == 200, beat.text
    assert (await _stored(db, agent[0])).ip_address == "fe80::1%eth0"
