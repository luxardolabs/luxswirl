"""One API token's requests, however many come at once, on the admin API and on /mcp.

A lookup stamps the token's last use, which holds the token's row: so one is looked up
at a time, and the requests that wait for it hold no database connection. The token's
budget is asked first, once it has been let through. Every request let through has been
looked up, and what is no token leaves nothing behind.
"""

from __future__ import annotations

import asyncio
import json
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
from app.mcp.server import in_flight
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
KNOWN = {
    "admin": rate_limit.admin_known_tokens,
    "mcp": rate_limit.mcp_known_tokens,
}
LIST = json.dumps(
    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
).encode()


def _mcp_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


@dataclass
class Wire:
    """Requests to the app, and to the MCP server mounted as the app mounts it."""

    web: AsyncClient
    mcp: AsyncClient

    async def send(self, surface: str, token: str) -> Response:
        headers = _mcp_headers(token)
        if surface == "admin":
            return await self.web.get("/api/v1/admin/me", headers=headers)
        return await self.mcp.post("/mcp/", headers=headers, content=LIST)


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


def _is_busy(answer: Response) -> None:
    assert answer.status_code == 429
    assert answer.headers["retry-after"] == str(rate_limit.BUSY_RETRY_AFTER_SECONDS)
    assert OVER in answer.text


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
    known = KNOWN[surface]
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
    monkeypatch.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 0.05)
    async with _wire() as wire, KNOWN[surface].turn(token):
        late = await asyncio.wait_for(wire.send(surface, token), 5)
    _is_busy(late)


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_lookup_that_never_ends_is_cut_off_and_leaves_its_turn(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    """As one that waits for a connection of a pool that is all in use does."""
    _, token = await _token(worker_db)

    def made(real: LookUp) -> LookUp:
        async def never(db: Any, sent: str) -> ApiPrincipal | None:
            await asyncio.Event().wait()
            return None

        return never

    async with _wire() as wire:
        with monkeypatch.context() as patched:
            patched.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 0.05)
            _look_up_by(patched, made)
            _is_busy(await asyncio.wait_for(wire.send(surface, token), 5))
        assert KNOWN[surface].held() == (0, 0)
        assert (await wire.send(surface, token)).status_code == 200


async def test_a_token_not_known_yet_waits_once_for_its_turn_and_for_room(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrong tokens hold all the room there is. The first request waits for room, the
    second for its turn and then for room: no longer than the first does."""
    _, token = await _token(worker_db)
    monkeypatch.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 1.0)
    clock = asyncio.get_running_loop().time
    wrong: list[str] = []

    def made(real: LookUp) -> LookUp:
        async def lookup(db: Any, sent: str) -> ApiPrincipal | None:
            if "wrong" in sent:
                wrong.append(sent)
                await asyncio.Event().wait()
            return await real(db, sent)

        return lookup

    async with _wire() as wire:

        async def timed() -> tuple[Response, float]:
            began = clock()
            return await wire.send("mcp", token), clock() - began

        _look_up_by(monkeypatch, made)
        # The guesses are cut off by the test alone, long after both requests.
        with monkeypatch.context() as patched:
            patched.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 60.0)
            guesses = [
                asyncio.create_task(wire.send("mcp", f"lsw_wrong{i}"))
                for i in range(10)
            ]
            await _until(lambda: len(wrong) == 10)
        first = asyncio.create_task(timed())
        await asyncio.sleep(0.5)
        second = asyncio.create_task(timed())
        for answer, took in await asyncio.gather(first, second):
            assert answer.status_code == 429
            assert took < 1.4
        for guess in guesses:
            guess.cancel()
        await asyncio.gather(*guesses, return_exceptions=True)


# ── /mcp looks the token up again once the body is in ───────────────────────


@asynccontextmanager
async def _bodies_held(
    wire: Wire, token: str, count: int
) -> AsyncIterator[tuple[asyncio.Event, list[asyncio.Task[Response]]]]:
    """Requests to /mcp let in, whose bodies come once the event is set."""
    go = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        yield LIST[:5]
        await go.wait()
        yield LIST[5:]

    sent = [
        asyncio.create_task(
            wire.mcp.post("/mcp/", headers=_mcp_headers(token), content=body())
        )
        for _ in range(count)
    ]
    await _until(lambda: in_flight.total() == count)
    yield go, sent


@pytest.mark.parametrize("surface", SURFACES)
async def test_one_tokens_lookups_hold_one_connection_while_its_row_is_held(
    worker_db: Any, surface: str
) -> None:
    """The row is held by another transaction, as a revoke holds it until it commits."""
    user_id, token = await _token(worker_db)
    _, other = await _token(worker_db)
    async with (
        _wire() as wire,
        pool_of(5) as in_use,
        _bodies_held(wire, token, 4 if surface == "mcp" else 0) as (go, sent),
    ):
        async with worker_db() as s:
            await s.execute(
                update(ApiToken).where(ApiToken.user_id == user_id).values(name="held")
            )
            if surface == "admin":
                sent = [
                    asyncio.create_task(wire.send("admin", token)) for _ in range(4)
                ]
            go.set()
            await asyncio.sleep(0.5)
            held = in_use() - 1  # this test's own, which holds the row
            beside = await asyncio.wait_for(wire.send("admin", other), 3)
            await s.rollback()
        codes = _codes(await asyncio.gather(*sent))
    assert held == 1
    assert beside.status_code == 200
    assert codes == [200] * 4


async def test_a_body_held_back_holds_no_turn(worker_db: Any) -> None:
    _, token = await _token(worker_db)
    async with _wire() as wire, _bodies_held(wire, token, 2) as (go, sent):
        assert rate_limit.mcp_known_tokens.held() == (1, 0)
        assert (await wire.send("mcp", token)).status_code == 200
        go.set()
        assert _codes(await asyncio.gather(*sent)) == [200, 200]


async def test_a_request_whose_second_turn_does_not_come_is_refused(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token = await _token(worker_db)
    known = rate_limit.mcp_known_tokens
    async with _wire() as wire, _bodies_held(wire, token, 1) as (go, (sent,)):
        monkeypatch.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 0.05)
        async with known.turn(token):
            go.set()
            _is_busy(await asyncio.wait_for(sent, 5))
        assert known.held() == (1, 0)
        assert in_flight.total() == 0


async def test_a_credentials_turns_are_taken_in_the_order_asked_for() -> None:
    known = KnownCredentials(each=2)
    order: list[int] = []

    async def use(number: int) -> None:
        async with known.turn("a"):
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
