"""How an API token is let in, on the admin API and on /mcp.

A lookup stamps the token's last use, which holds the token's row until it is
committed. So one token's requests are looked up one at a time: many at once would
each hold a database connection while they waited for that one row, and every other
request would wait for a connection. The token's budget is asked before the lookup, so
what is past it costs the database nothing.

Only a token that was let through before has a budget to ask: what is not known to be a
token is looked up first, so wrong ones are never counted and leave nothing behind.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from app.core import rate_limit
from app.core.rate_limit import KeyedLimiter, KnownCredentials
from app.schemas.api_token_schema import ApiPrincipal


class TooManyCalls(Exception):
    """The token has made the requests it may for now, or too many at once: `wait` is
    the seconds until it may again. `token_id` is None for one not let through yet."""

    def __init__(self, wait: int, token_id: UUID | None) -> None:
        super().__init__("Too many requests for this API token")
        self.wait = wait
        self.token_id = token_id


class TooManyGuesses(Exception):
    """The client has presented the wrong tokens it may for now: `wait` is the seconds
    until it may present one that is not known again."""

    def __init__(self, wait: int) -> None:
        super().__init__("Too many authentication attempts")
        self.wait = wait


@dataclass(frozen=True)
class TokenGate:
    """One surface's way in for API tokens.

    Args:
        surface: The surface's name in its limiters
        calls: The requests each token may make there
        known: The tokens it has let through
        guesses: The wrong tokens a client may present there, or None for no limit
    """

    surface: str
    calls: KeyedLimiter
    known: KnownCredentials
    guesses: KeyedLimiter | None = None

    async def admit(
        self,
        token: str,
        client: str,
        look_up: Callable[[str], Awaitable[ApiPrincipal | None]],
    ) -> ApiPrincipal | None:
        """Who `token` acts as now by `look_up`, or None when it authenticates nobody.
        The request is counted once: before the lookup when the token is known by then,
        else once it is let through.

        Raises:
            TooManyCalls: the token's budget is spent, or it was not let in in time
            TooManyGuesses: the token is not known, and `client` is at its limit
        """
        counted = self._count_known(token)
        async with self._turn(token):
            # A request before this one may have made the token known.
            counted = counted or self._count_known(token)
            principal = await self._judged(token, client, look_up)
            if principal is None:
                return None
            self.known.add(token, principal.user.id, principal.token_id)
            if not counted:
                self._count(principal.token_id)
            return principal

    async def judge_again(
        self,
        token: str,
        client: str,
        look_up: Callable[[str], Awaitable[ApiPrincipal | None]],
    ) -> ApiPrincipal | None:
        """Who the `token` of a request let in already acts as now, or None when it no
        longer authenticates. Counts nothing against the token's budget.

        Raises:
            TooManyCalls: the token's turn did not come in time
        """
        async with self._turn(token):
            principal = await look_up(token)
            if principal is None:
                self._refuse_known(token, client)
            return principal

    @asynccontextmanager
    async def _turn(self, token: str) -> AsyncIterator[None]:
        """The token's turn. The wait for it and all that is done in it, the wait for
        room or for a database connection included, end together at
        CREDENTIAL_WAIT_SECONDS: nobody would be left to read a later answer."""
        try:
            async with (
                asyncio.timeout(rate_limit.CREDENTIAL_WAIT_SECONDS) as limit,
                self.known.turn(token),
            ):
                yield
        except TimeoutError as exc:
            if not limit.expired():
                raise
            raise TooManyCalls(
                rate_limit.BUSY_RETRY_AFTER_SECONDS, self.known.token_id_of(token)
            ) from exc

    def _refuse_known(self, token: str, client: str) -> None:
        """Count the refusal of a token let through before, which held no room in the
        limit on wrong ones, and treat its next use as any other token's."""
        self.known.forget(token)
        if self.guesses is not None:
            self.guesses.count(self.surface, client)

    async def _judged(
        self,
        token: str,
        client: str,
        look_up: Callable[[str], Awaitable[ApiPrincipal | None]],
    ) -> ApiPrincipal | None:
        """`look_up`'s answer. A token let through before is no guess: it neither waits
        for room in the limit on wrong ones nor stops at a spent one. Any other holds
        room until it is answered, so wrong tokens sent at once are held to the limit
        as those sent in turn are."""
        if token in self.known:
            principal = await look_up(token)
            if principal is None:
                self._refuse_known(token, client)
            return principal
        if self.guesses is None:
            return await look_up(token)
        attempt = await self.guesses.reserve(self.surface, client)
        if isinstance(attempt, int):
            raise TooManyGuesses(attempt)
        refused = False
        try:
            principal = await look_up(token)
            refused = principal is None
        finally:
            attempt.settle(refused=refused)
        return principal

    def _count_known(self, token: str) -> bool:
        """Count the request when its token is known; whether it was counted."""
        token_id = self.known.token_id_of(token)
        if token_id is None:
            return False
        self._count(token_id)
        return True

    def _count(self, token_id: UUID) -> None:
        wait = self.calls.retry_after(self.surface, str(token_id))
        if wait is not None:
            raise TooManyCalls(wait, token_id)
