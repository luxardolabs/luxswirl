"""One API token's requests, however many come at once, on the admin API and on /mcp.

A lookup stamps the token's last use, which holds the token's row: so one is looked up
at a time, and the requests that wait for it hold no database connection. The token's
budget is asked first, once it has been let through. Every request let through has been
looked up, and what is no token leaves nothing behind.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import KnownCredentials
from app.main import app
from app.models.api_call_model import ApiCall
from app.models.api_token_model import ApiToken
from app.models.user_model import User
from app.schemas.api_token_schema import ApiPrincipal
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent
from fixtures.mcp_wire import mcp_http, token_for, user_with_token
from fixtures.small_pool import pool_of
from httpx import ASGITransport, AsyncClient, Response
from limits import RateLimitItemPerMinute
from sqlalchemy import func, select, update

pytestmark = pytest.mark.integration

SURFACES = ("admin", "mcp")
BUDGET = 3
OVER = "Too many requests for this API token"


@dataclass
class Wire:
    """Requests to the app, and to the MCP server mounted as the app mounts it."""

    web: AsyncClient
    mcp: AsyncClient

    async def send(self, surface: str, token: str) -> Response:
        bearer = {"Authorization": f"Bearer {token}"}
        if surface == "admin":
            return await self.web.get("/api/v1/admin/me", headers=bearer)
        return await self.mcp.post(
            "/mcp/",
            headers=bearer | {"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )


@asynccontextmanager
async def _wire() -> AsyncIterator[Wire]:
    async with (
        mcp_http() as mcp,
        AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url=f"https://{settings.allowed_hosts[0]}",
        ) as web,
    ):
        yield Wire(web, mcp)


@pytest.fixture
def small_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    for calls in (rate_limit.admin_token_calls, rate_limit.mcp_token_calls):
        monkeypatch.setattr(calls, "limits", (RateLimitItemPerMinute(BUDGET),))


async def _token(worker_db: Any, role: str = "viewer") -> tuple[UUID, str]:
    async with worker_db() as s:
        user, token = await user_with_token(s, role, ["*"])
        await s.commit()
        return user.id, token


type LookUp = Callable[[Any, str], Awaitable[ApiPrincipal | None]]


def _look_up_by(
    monkeypatch: pytest.MonkeyPatch, made: Callable[[LookUp], LookUp]
) -> None:
    monkeypatch.setattr(
        ApiTokenCoreService, "authenticate", made(ApiTokenCoreService.authenticate)
    )


class Lookups:
    """Every token looked up, and how many of one token's ran at once."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.of: list[str] = []
        self.running: list[str] = []
        self.most = 0

        def made(real: LookUp) -> LookUp:
            async def counted(db: Any, token: str) -> ApiPrincipal | None:
                self.of.append(token)
                self.running.append(token)
                self.most = max(self.most, self.running.count(token))
                try:
                    await asyncio.sleep(0.01)
                    return await real(db, token)
                finally:
                    self.running.remove(token)

            return counted

        _look_up_by(monkeypatch, made)


async def _until(true: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not true():
            await asyncio.sleep(0.01)


def _codes(answers: list[Response]) -> list[int]:
    return [answer.status_code for answer in answers]


# ── One token's flood beside everybody else ─────────────────────────────────


@pytest.mark.parametrize("seen", [True, False], ids=["in-use", "new"])
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_tokens_flood_holds_one_connection_and_keeps_nobody_waiting(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, surface: str, seen: bool
) -> None:
    """The flood's lookup is held up as long as the test likes. Another user, a page and
    a heartbeat are answered meanwhile, on the two connections the flood leaves."""
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    _, flooder = await _token(worker_db)
    _, other = await _token(worker_db)
    reader, _ = await _token(worker_db)
    async with worker_db() as s:
        _, session = await AuthCoreService().create_session(s, reader)
        agent = make_agent(approval_status="pending")
        s.add(agent)
        await s.flush()
        _, key = await AgentCoreService.approve_agent(s, agent.id, actor_is_admin=True)
        beat = {"agent_id": str(agent.id), "timestamp": utc_now().isoformat()}
        await s.commit()

    released = asyncio.Event()
    held: list[str] = []

    async with _wire() as wire, pool_of(3) as in_use:
        if seen:
            assert (await wire.send(surface, flooder)).status_code == 200

        def made(real: LookUp) -> LookUp:
            async def stuck(db: Any, token: str) -> ApiPrincipal | None:
                if token == flooder:
                    await db.connection()
                    held.append(token)
                    await released.wait()
                return await real(db, token)

            return stuck

        _look_up_by(monkeypatch, made)
        flood = [asyncio.create_task(wire.send(surface, flooder)) for _ in range(20)]
        await _until(lambda: bool(held))
        await asyncio.sleep(0.2)
        connections = in_use()
        assert (len(held), connections) == (1, 1)

        answers = await asyncio.gather(
            wire.send(surface, other),
            wire.web.get(
                "/dashboard",
                headers={
                    "Cookie": f"{settings.security.session_cookie_name}={session}"
                },
            ),
            wire.web.post(
                "/api/v1/agent/heartbeat",
                headers={"Authorization": f"Bearer {key}"},
                json=beat,
            ),
        )
        assert _codes(answers) == [200, 200, 200]
        assert not any(request.done() for request in flood)

        released.set()
        codes = _codes(await asyncio.gather(*flood))
    # /mcp also refuses a fifth request of one token in flight.
    assert set(codes) <= ({200} if surface == "admin" else {200, 429})
    assert 200 in codes


# ── The budget, before the lookup ────────────────────────────────────────────


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_token_past_its_budget_is_refused_without_a_lookup(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    small_budget: None,
    surface: str,
) -> None:
    user_id, token = await _token(worker_db)
    async with worker_db() as s:
        second = await token_for(s, user_id, ["*"])
        await s.commit()
    async with _wire() as wire:
        for _ in range(BUDGET):
            assert (await wire.send(surface, token)).status_code == 200
        lookups = Lookups(monkeypatch)
        over = await asyncio.gather(*(wire.send(surface, token) for _ in range(5)))
        assert lookups.of == []
        assert _codes(over) == [429] * 5
        assert all(int(answer.headers["retry-after"]) >= 1 for answer in over)
        # The user's other token has a budget of its own, and so has the other surface.
        assert (await wire.send(surface, second)).status_code == 200
        for elsewhere in SURFACES:
            if elsewhere != surface:
                assert (await wire.send(elsewhere, token)).status_code == 200


@pytest.mark.parametrize("seen", [True, False], ids=["in-use", "new"])
@pytest.mark.parametrize("surface", SURFACES)
async def test_requests_sent_at_once_are_each_counted_once(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    small_budget: None,
    surface: str,
    seen: bool,
) -> None:
    _, token = await _token(worker_db)
    async with _wire() as wire:
        if seen:
            assert (await wire.send(surface, token)).status_code == 200
        left = BUDGET - seen
        lookups = Lookups(monkeypatch)
        answers = await asyncio.gather(*(wire.send(surface, token) for _ in range(10)))
    assert (_codes(answers).count(200), _codes(answers).count(429)) == (left, 10 - left)
    assert all(OVER in a.text for a in answers if a.status_code == 429)
    # /mcp looks a token up again once the request's body is in.
    assert len(lookups.of) == left * (1 if surface == "admin" else 2)
    if surface == "admin":
        assert lookups.most == 1
        async with worker_db() as s:
            rows = await s.scalar(select(func.count()).select_from(ApiCall))
        assert rows == BUDGET


# ── What changes between two requests that wait ─────────────────────────────


async def _revoke(db: Any, user_id: UUID) -> None:
    await db.execute(
        update(ApiToken).where(ApiToken.user_id == user_id).values(revoked_at=utc_now())
    )


async def _expire(db: Any, user_id: UUID) -> None:
    await db.execute(
        update(ApiToken)
        .where(ApiToken.user_id == user_id)
        .values(expires_at=utc_now() - timedelta(seconds=1))
    )


async def _demote(db: Any, user_id: UUID) -> None:
    await db.execute(update(User).where(User.id == user_id).values(role="viewer"))


async def _disable(db: Any, user_id: UUID) -> None:
    await db.execute(update(User).where(User.id == user_id).values(is_active=False))


@pytest.mark.parametrize(
    ("change", "refused"),
    [(_revoke, 401), (_expire, 401), (_demote, 403), (_disable, 401)],
    ids=["revoked", "expired", "demoted", "disabled"],
)
async def test_a_request_that_waited_is_judged_by_what_holds_at_its_own_turn(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, change: Any, refused: int
) -> None:
    user_id, token = await _token(worker_db, "admin")
    first_in, both_sent = asyncio.Event(), asyncio.Event()
    looked_up = 0

    def made(real: LookUp) -> LookUp:
        async def between(db: Any, sent: str) -> ApiPrincipal | None:
            nonlocal looked_up
            looked_up += 1
            if looked_up == 1:
                first_in.set()
                await both_sent.wait()
            else:
                async with worker_db() as own:
                    await change(own, user_id)
                    await own.commit()
            return await real(db, sent)

        return between

    async with _wire() as wire:

        async def settings_page() -> int:
            answer = await wire.web.get(
                "/api/v1/admin/settings", headers={"Authorization": f"Bearer {token}"}
            )
            return answer.status_code

        assert await settings_page() == 200
        _look_up_by(monkeypatch, made)
        first = asyncio.create_task(settings_page())
        await first_in.wait()
        second = asyncio.create_task(settings_page())
        await asyncio.sleep(0.1)
        waited = looked_up == 1
        both_sent.set()
        # The first may meet the change as it commits: it reads alone, so either way
        # it is answered, never with an error of the server's.
        assert await first in (200, 401)
        assert await second == refused
        assert waited, "the second was looked up beside the first"


# ── What is no token ─────────────────────────────────────────────────────────


async def test_wrong_tokens_are_no_ones_budget_and_leave_nothing_behind(
    worker_db: Any, small_budget: None
) -> None:
    """There is no limit on them at the admin API, sent once or over and over."""
    _, token = await _token(worker_db)
    wrong = [f"lsw_{uuid4().hex}{i:011d}" for i in range(40)]
    async with _wire() as wire:
        rate_limit.admin_known_tokens.reset()
        answers = await asyncio.gather(
            *(wire.send("admin", w) for w in [*wrong, *([wrong[0]] * 5 * BUDGET)])
        )
        assert set(_codes(answers)) == {401}
        assert rate_limit.admin_known_tokens.held() == (0, 0)
        assert not rate_limit.admin_token_calls.storage.storage

        codes = [(await wire.send("admin", token)).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        assert rate_limit.admin_known_tokens.held() == (1, 0)


async def test_a_token_no_longer_accepted_is_forgotten(worker_db: Any) -> None:
    user_id, token = await _token(worker_db)
    async with _wire() as wire:
        rate_limit.admin_known_tokens.reset()
        assert (await wire.send("admin", token)).status_code == 200
        async with worker_db() as s:
            await _revoke(s, user_id)
            await s.commit()
        assert (await wire.send("admin", token)).status_code == 401
        assert rate_limit.admin_known_tokens.held() == (0, 0)


# ── A turn is never left held ────────────────────────────────────────────────


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_request_cut_off_leaves_its_turn_to_the_next(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    """The one being looked up is cut off, and so is one that waits: the next is served.
    A server that stops cuts them all off, and nothing is held after."""
    _, token = await _token(worker_db)
    known = (
        rate_limit.admin_known_tokens
        if surface == "admin"
        else rate_limit.mcp_known_tokens
    )
    never = asyncio.Event()
    stuck: list[str] = []

    def made(real: LookUp) -> LookUp:
        async def lookup(db: Any, sent: str) -> ApiPrincipal | None:
            if not never.is_set():
                stuck.append(sent)
                await never.wait()
            return await real(db, sent)

        return lookup

    async with _wire() as wire:
        _look_up_by(monkeypatch, made)
        looked_up, waiting, served = (
            asyncio.create_task(wire.send(surface, token)) for _ in range(3)
        )
        await _until(lambda: len(stuck) == 1 and known.held()[1] == 1)
        waiting.cancel()
        await asyncio.sleep(0)
        looked_up.cancel()
        await _until(lambda: len(stuck) == 2)
        never.set()
        assert (await served).status_code == 200
        assert waiting.cancelled()
        assert looked_up.cancelled()
        assert known.held()[1] == 0

        never.clear()
        all_of_them = [asyncio.create_task(wire.send(surface, token)) for _ in range(4)]
        await _until(lambda: len(stuck) == 3)
        for request in all_of_them:
            request.cancel()
        await asyncio.gather(*all_of_them, return_exceptions=True)
        assert known.held()[1] == 0


async def test_a_lookup_that_fails_leaves_its_turn_to_the_next(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token = await _token(worker_db)
    failed: list[str] = []

    def made(real: LookUp) -> LookUp:
        async def lookup(db: Any, sent: str) -> ApiPrincipal | None:
            if not failed:
                failed.append(sent)
                await asyncio.sleep(0.05)
                raise RuntimeError("the database is gone")
            return await real(db, sent)

        return lookup

    async with _wire() as wire:
        _look_up_by(monkeypatch, made)
        answers = await asyncio.gather(*(wire.send("admin", token) for _ in range(3)))
        assert sorted(_codes(answers)) == [200, 200, 500]
        assert rate_limit.admin_known_tokens.held()[1] == 0


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_request_waits_for_its_turn_only_so_long(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    _, token = await _token(worker_db)
    released = asyncio.Event()
    looked_up: list[str] = []

    def made(real: LookUp) -> LookUp:
        async def lookup(db: Any, sent: str) -> ApiPrincipal | None:
            looked_up.append(sent)
            await released.wait()
            return await real(db, sent)

        return lookup

    monkeypatch.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 0.05)
    async with _wire() as wire:
        _look_up_by(monkeypatch, made)
        first = asyncio.create_task(wire.send(surface, token))
        await _until(lambda: bool(looked_up))
        late = await asyncio.wait_for(wire.send(surface, token), 5)
        released.set()
        assert (await first).status_code == 200
    assert late.status_code == 429
    assert late.headers["retry-after"] == str(rate_limit.BUSY_RETRY_AFTER_SECONDS)
    assert OVER in late.text


async def test_a_credentials_turns_are_taken_in_the_order_asked_for() -> None:
    known = KnownCredentials(each=2)
    order: list[int] = []

    async def use(number: int) -> None:
        async with known.turn("a") as reached:
            assert reached
            order.append(number)
            await asyncio.sleep(0)

    async with known.turn("a"), known.turn("b"):
        uses = [asyncio.create_task(use(n)) for n in range(3)]
        await asyncio.sleep(0)
        assert order == []
        assert known.held() == (0, 2)
    await asyncio.gather(*uses)
    assert order == [0, 1, 2]
    assert known.held() == (0, 0)
