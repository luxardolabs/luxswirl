"""Wrong tokens sent to /mcp at once are held to the limit wrong tokens sent in turn
are, and a right token beside them is refused only once the limit is spent.

A check in flight holds room in its client's count until it is known whether its token
was refused. A request that finds the room held waits for it: only refusals spend the
limit, so any number of right tokens from one address are all let through.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.core import rate_limit
from app.core.rate_limit import (
    BUSY_RETRY_AFTER_SECONDS,
    CredentialAttempt,
    KeyedLimiter,
    buckets_in_flight,
    reset_in_flight,
)
from app.db.database import AsyncSessionLocal
from app.schemas.api_token_schema import ApiPrincipal, ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.factories import make_user
from fixtures.mcp_wire import mcp_http

pytestmark = pytest.mark.integration

ALLOWED = 10
SURFACE = "test-surface"
CLIENT = "client-a"


@pytest.fixture(autouse=True)
def _nothing_in_flight() -> Iterator[None]:
    reset_in_flight()
    yield
    reset_in_flight()


class _Lookups:
    """Every token lookup takes a moment, as a database's does; `most` is how many
    ran at once and `refused` how many found no token."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.running = 0
        self.most = 0
        self.refused = 0
        real = ApiTokenCoreService.authenticate

        async def slow(db: Any, token: str) -> ApiPrincipal | None:
            self.running += 1
            self.most = max(self.most, self.running)
            try:
                await asyncio.sleep(0.05)
                principal = await real(db, token)
            finally:
                self.running -= 1
            if principal is None:
                self.refused += 1
            return principal

        monkeypatch.setattr(ApiTokenCoreService, "authenticate", slow)


async def _tokens(count: int) -> list[str]:
    async with AsyncSessionLocal() as session:
        user = make_user(role="viewer")
        session.add(user)
        await session.flush()
        tokens = [
            (
                await ApiTokenCoreService.create_token(
                    session,
                    user.id,
                    ApiTokenCreate(name=f"burst-{uuid4().hex[:8]}", scopes=["*"]),
                )
            )[1]
            for _ in range(count)
        ]
        await session.commit()
    return tokens


def _wrong(count: int) -> list[str]:
    return [f"lsw_{uuid4().hex}{i:011d}" for i in range(count)]


async def _send(http: httpx.AsyncClient, token: str) -> int:
    response = await http.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    return response.status_code


async def test_a_burst_of_wrong_tokens_is_held_to_the_limit(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups = _Lookups(monkeypatch)

    async with mcp_http() as http:
        codes = await asyncio.gather(*(_send(http, t) for t in _wrong(50)))

    assert (codes.count(401), codes.count(429)) == (ALLOWED, 50 - ALLOWED), codes
    assert lookups.refused == ALLOWED
    assert buckets_in_flight() == 0


async def test_right_tokens_sent_at_once_are_all_let_through(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = await _tokens(2 * ALLOWED + 5)
    lookups = _Lookups(monkeypatch)

    async with mcp_http() as http:
        codes = await asyncio.gather(*(_send(http, t) for t in tokens))
        # None of them was counted: the whole limit is still there for wrong ones.
        after = [await _send(http, t) for t in _wrong(ALLOWED + 1)]

    assert codes == [200] * len(tokens), codes
    assert after == [401] * ALLOWED + [429], after
    assert lookups.refused == ALLOWED


async def test_right_tokens_beside_wrong_ones_under_the_limit_are_let_through(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    right = await _tokens(ALLOWED + 5)
    wrong = _wrong(ALLOWED - 1)
    _Lookups(monkeypatch)

    async with mcp_http() as http:
        sent = [*wrong, *right]
        codes = await asyncio.gather(*(_send(http, t) for t in sent))

    assert codes == [401] * len(wrong) + [200] * len(right), codes


async def test_a_lookup_that_fails_counts_nothing_and_frees_its_room(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(db: Any, token: str) -> ApiPrincipal | None:
        await asyncio.sleep(0.01)
        raise RuntimeError("the database is gone")

    with monkeypatch.context() as patched:
        patched.setattr(ApiTokenCoreService, "authenticate", broken)
        async with mcp_http() as http:
            failed = await asyncio.gather(
                *(_send(http, t) for t in _wrong(2 * ALLOWED)), return_exceptions=True
            )
    assert all(isinstance(f, RuntimeError) for f in failed), failed
    assert buckets_in_flight() == 0
    assert rate_limit.credential_attempts.over_limit("mcp-auth", "127.0.0.1") is None


async def _held(limiter: KeyedLimiter, count: int) -> list[CredentialAttempt]:
    held = []
    for _ in range(count):
        attempt = await limiter.reserve(SURFACE, CLIENT)
        assert isinstance(attempt, CredentialAttempt)
        held.append(attempt)
    return held


async def test_waiting_requests_are_answered_as_the_checks_before_them_end() -> None:
    limiter = KeyedLimiter("2/minute;5/hour")
    first, second = await _held(limiter, 2)
    waiting = [asyncio.create_task(limiter.reserve(SURFACE, CLIENT)) for _ in range(3)]
    await asyncio.sleep(0)
    assert not any(task.done() for task in waiting)

    first.settle(refused=False)
    third = await asyncio.wait_for(waiting[0], 1)
    assert isinstance(third, CredentialAttempt)
    await asyncio.sleep(0)
    assert not waiting[1].done()

    # Two refusals spend the minute: whoever still waits is told so at once.
    second.settle(refused=True)
    third.settle(refused=True)
    waits = await asyncio.wait_for(asyncio.gather(*waiting[1:]), 1)
    assert all(isinstance(w, int) and w >= 1 for w in waits), waits
    assert buckets_in_flight() == 0


async def test_a_waiting_request_that_goes_away_leaves_its_turn_to_the_next() -> None:
    limiter = KeyedLimiter("1/minute")
    (held,) = await _held(limiter, 1)
    gone, next_one = (
        asyncio.create_task(limiter.reserve(SURFACE, CLIENT)) for _ in range(2)
    )
    await asyncio.sleep(0)
    held.settle(refused=False)
    gone.cancel()

    attempt = await asyncio.wait_for(next_one, 1)

    assert isinstance(attempt, CredentialAttempt)
    assert gone.cancelled()


async def test_a_request_waits_only_so_long(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit, "CREDENTIAL_WAIT_SECONDS", 0.05)
    limiter = KeyedLimiter("1/minute")
    await _held(limiter, 1)

    assert await limiter.reserve(SURFACE, CLIENT) == BUSY_RETRY_AFTER_SECONDS


async def test_one_client_never_waits_for_anothers_checks() -> None:
    limiter = KeyedLimiter("1/minute")
    await _held(limiter, 1)

    other = await asyncio.wait_for(limiter.reserve(SURFACE, "client-b"), 1)

    assert isinstance(other, CredentialAttempt)
