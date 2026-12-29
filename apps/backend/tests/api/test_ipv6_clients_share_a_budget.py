"""One IPv6 customer has one budget, whichever of its addresses it calls from.

A customer is given up to a whole /48 and may take any address in it, so a limit kept
by the full address, or by the /64, opens a fresh budget with each one. Every limit by
address counts an IPv6 client by its /48, and an IPv4 address written as IPv6 as the IPv4 one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.heartbeat_token import new_heartbeat_token
from app.core.rate_limit import limiter
from app.main import app
from app.mcp.server import create_mcp_app
from app.services.core import admin_bootstrap_core_service as sign_ins
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from fixtures.factories import make_agent
from httpx import ASGITransport, AsyncClient, Response
from limits import parse
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_WRONG = {"Authorization": "Bearer not-the-right-key"}


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch: pytest.MonkeyPatch) -> object:
    def reset() -> None:
        limiter.reset()
        rate_limit.credential_attempts.reset()
        rate_limit.reset_ping_limits()

    monkeypatch.setattr(settings.security, "auth_enabled", True)
    reset()
    yield
    reset()


@pytest_asyncio.fixture
async def pending(db: AsyncSession) -> AsyncIterator[UUID]:
    agent = make_agent(approval_status="pending", api_key_hash=None)
    db.add(agent)
    await db.flush()
    yield agent.id


def _client(address: str, *, mcp: bool = False) -> AsyncClient:
    transport = ASGITransport(
        app=create_mcp_app() if mcp else app, client=(address, 4711)
    )
    return AsyncClient(transport=transport, base_url="https://test")


async def _sign_in(address: str, _: UUID) -> Response:
    async with _client(address) as http:
        return await http.post(
            "/login", data={"username": "nobody", "password": "a wrong one"}
        )


async def _register(address: str, _: UUID) -> Response:
    async with _client(address) as http:
        return await http.post(
            "/api/v1/agent/register", json={"hostname": "probe"}, headers=_WRONG
        )


async def _recover(address: str, agent_id: UUID) -> Response:
    async with _client(address) as http:
        return await http.post(f"/api/v1/agent/{agent_id}/recover-key", headers=_WRONG)


async def _beat(address: str, agent_id: UUID) -> Response:
    async with _client(address) as http:
        return await http.post(
            "/api/v1/agent/heartbeat",
            json={
                "agent_id": str(agent_id),
                "timestamp": utc_now().isoformat(),
                "status": "online",
            },
            headers={"X-Agent-Recovery-Secret": "not-the-secret"},
        )


async def _ping(address: str, _: UUID) -> Response:
    async with _client(address) as http:
        return await http.post(f"/api/v1/ping/{new_heartbeat_token()}")


async def _mcp(address: str, _: UUID) -> Response:
    async with _client(address, mcp=True) as http:
        return await http.post(
            "/mcp/", json={}, headers={"Authorization": "Bearer lsw_wrong"}
        )


type Attempt = Callable[[str, UUID], Awaitable[Response]]

SURFACES: list[tuple[Attempt, Callable[[], int]]] = [
    (_sign_in, lambda: parse(settings.security.login_rate_limit).amount),
    (_register, lambda: parse(settings.security.registration_rate_limit).amount),
    (_recover, lambda: parse(settings.security.registration_rate_limit).amount),
    (_beat, lambda: parse(settings.security.registration_rate_limit).amount),
    (_ping, lambda: rate_limit.PING_GUESSES),
    (_mcp, lambda: 10),
]


@pytest.mark.parametrize(
    ("attempt", "limit"), SURFACES, ids=[a.__name__.strip("_") for a, _ in SURFACES]
)
async def test_the_addresses_of_one_network_spend_one_budget(
    pending: UUID, attempt: Attempt, limit: Callable[[], int]
) -> None:
    allowed = limit()

    codes = [
        (await attempt(f"2001:db8:1:{n:x}::1", pending)).status_code
        for n in range(1, allowed + 2)
    ]
    another = await attempt("2001:db8:2::1", pending)

    assert 429 not in codes[:-1], codes
    assert codes[-1] == 429, codes
    assert another.status_code == codes[0]


async def test_an_ipv4_client_is_one_however_its_address_is_written(
    pending: UUID,
) -> None:
    allowed = parse(settings.security.registration_rate_limit).amount

    for _ in range(allowed):
        await _recover("::ffff:192.0.2.1", pending)

    assert (await _recover("192.0.2.1", pending)).status_code == 429
    assert (await _recover("192.0.2.2", pending)).status_code == 401


@pytest.mark.parametrize(
    ("address", "client"),
    [
        ("2001:db8:1:2:aaaa::7", "2001:db8:1::/48"),
        ("fe80::1%eth0", "fe80::/48"),
        ("::ffff:192.0.2.1", "192.0.2.1"),
        ("192.0.2.1", "192.0.2.1"),
        ("unknown", "unknown"),
        ("2001:db8:1::/48", "2001:db8:1::/48"),
    ],
)
def test_the_client_an_address_is_counted_under(address: str, client: str) -> None:
    assert rate_limit.rate_limit_client(address) == client


@pytest.mark.parametrize(
    "address",
    ["2001:db8:1:2:aaaa::7", "2001:db8:1:ffff::1", "::ffff:192.0.2.1", "192.0.2.1"],
)
async def test_the_sign_in_throttle_counts_the_same_client(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """The account throttle behind the sign-in limit has a rule of its own, in the
    fleet's module: the two name one visitor alike."""
    keys: list[str] = []
    reserve = sign_ins.sign_in_reserve

    async def noted(db: AsyncSession, key: str) -> float:
        keys.append(key)
        return await reserve(db, key)

    monkeypatch.setattr(sign_ins, "sign_in_reserve", noted)
    await AdminBootstrapCoreService().sign_in(db, "nobody", "wrong", client=address)

    assert keys
    assert {key.rpartition("|")[2] for key in keys} == {
        rate_limit.rate_limit_client(address)
    }
