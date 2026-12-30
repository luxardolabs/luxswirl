"""Rate limiting configuration for LuxSwirl Server.

Provides a centralized Limiter instance keyed on the trusted-proxy-aware
client IP (`rate_limit_client`) — so per-client buckets work correctly behind nginx / traefik / k8s
ingress without exposing rate-limit bypass via attacker-supplied X-Forwarded-For.

See core.request_helpers.client_ip_from_request for the trust model.
"""

import asyncio
import hashlib
import itertools
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from ipaddress import IPv6Address, IPv6Network, ip_address
from uuid import UUID

from limits import RateLimitItem, parse_many
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter, RateLimiter
from slowapi import Limiter
from starlette.requests import Request

from app.core.api_credential import bearer_value
from app.core.config import settings
from app.core.rate_limit_format import check_rate_limit
from app.core.request_helpers import client_ip_from_request

# How much of an IPv6 address names one client: one customer is normally given a whole
# /48 or /56 (RIPE document 690) and may take any address in it
# (FLEET-RATE-LIMIT-STANDARD). The sign-in throttle (`AdminBootstrapCoreService`)
# counts by the same prefix.
_IPV6_CLIENT_PREFIX = 48


def rate_limit_client(address: str) -> str:
    """The client a limit counts `address` under: an IPv6 address by its network, so
    one customer cannot open a fresh budget with each of its addresses, one that is an
    IPv4 address written as IPv6 by the IPv4 one, anything else as it is. Every
    limit by address keys on this; the audit and the agent's record keep the address."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return address  # `unknown`, or a client named already
    if not isinstance(parsed, IPv6Address):
        return str(parsed)
    if parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)
    # By its number, which leaves out the zone a link-local address can carry.
    return str(IPv6Network((int(parsed), _IPV6_CLIENT_PREFIX), strict=False))


def _rate_limit_key(request: Request) -> str:
    """slowapi key function: the real client, with trusted-proxy XFF handling."""
    return rate_limit_client(client_ip_from_request(request))


def api_token_rate_limit_key(request: Request) -> str:
    """slowapi key function for the admin API: the calling token, by its hash.

    The route's dependency has already authenticated the token when the limit
    is checked, so every bucket is one real token, read from the header as the
    sign-in reads it, so that no other way of writing it opens another. The limiter's storage and
    its log lines keep a digest of the token under this key's own label: never
    the token, nor the hash the database stores.
    """
    token = bearer_value(request.headers.get("authorization"))
    digest = hashlib.sha256(b"rate-limit:" + token.encode("utf-8"))
    return "api-token:" + digest.hexdigest()


def web_session_rate_limit_key(request: Request) -> str:
    """slowapi key function for a signed-in web route: the caller's session, by a
    digest of its cookie.

    The route's dependency has already authenticated the session when the limit is
    checked, so every bucket is one signed-in session, and many users behind one
    address do not share it. Neither the cookie nor the hash the database stores
    reaches the limiter's storage or its log lines.
    """
    token = request.cookies.get(settings.security.session_cookie_name, "")
    digest = hashlib.sha256(b"rate-limit:web-session:" + token.encode("utf-8"))
    return "web-session:" + digest.hexdigest()


# One editor's bulk previews: each probes up to PROBES_AT_ONCE addresses at once, so
# stacked previews are bounded here. The form waits 500 ms after each edit and drops
# the request still in flight, so typing stays well under it.
BULK_PREVIEW_RATE_LIMIT = "30/minute"


# Global limiter — imported by routers that need @limiter.limit(...) decorators.
# One count per limited function, not per concrete path: a path parameter the
# caller picks (`/users/{user_id}/reset-password`) would otherwise open a fresh
# budget for every value (FLEET-RATE-LIMIT-STANDARD §3).
limiter = Limiter(key_func=_rate_limit_key, key_style="endpoint")


@dataclass(frozen=True)
class RateLimits:
    """The per-route limits the Settings page governs, as `count/period` strings.

    Each starts at its environment setting. `SettingsCoreService` loads the
    stored settings at startup and replaces a limit whenever its setting is
    set or reset, by any path.
    """

    login: str = settings.security.login_rate_limit
    api: str = settings.security.api_rate_limit
    registration: str = settings.security.registration_rate_limit


_current = RateLimits()


def current_rate_limits() -> RateLimits:
    """The limits in effect now."""
    return _current


def update_rate_limits(
    login: str | None = None,
    api: str | None = None,
    registration: str | None = None,
) -> None:
    """Replace the limits given; the others are kept.

    Raises:
        ValueError: A limit given is not a rate limit (see `check_rate_limit`).
    """
    global _current
    changes = {
        name: check_rate_limit(value)
        for name, value in (
            ("login", login),
            ("api", api),
            ("registration", registration),
        )
        if value is not None
    }
    _current = replace(_current, **changes)


# The limit each decorated route reads on every request it counts.
def login_rate_limit() -> str:
    """The limit on password checks: /login and the change-password form."""
    return _current.login


def api_rate_limit() -> str:
    """The limit on the Prometheus /metrics endpoint."""
    return _current.api


def registration_rate_limit() -> str:
    """The limit on registration-key checks: agent registrations, and the
    credentials refused on key recoveries and pending heartbeats."""
    return _current.registration


# The buckets counting refused credentials, where the right credential is
# presented over and over and must never run out. Only a refusal is counted in
# the limit's window. A check still in flight is held apart, in this process,
# until it is settled: a burst of concurrent guesses cannot all pass a count
# none has made yet, and right credentials in flight together never spend the
# window.
#
# A pending agent's heartbeat: its recovery secret, the one credential that
# speaks for it. A pending agent heartbeats with the right secret every
# interval. Each (client address, agent) pair has
# its own count, so an agent whose credential keeps being refused locks out
# only itself; an unknown agent id is refused before any credential is checked.
_HEARTBEAT_PENDING_REFUSALS = "heartbeat-pending-credential-refusals"
# A key recovery: the registration key, then the agent's recovery secret. Every
# agent behind one address recovers after an approval, a regenerate or a
# revoke. One count per client address, whatever agent id the path names, so a
# guess cannot open a fresh budget by naming another agent.
_KEY_RECOVERY_REFUSALS = "key-recovery-credential-refusals"

# Checks in flight, per bucket: the monotonic time each began. Every path that
# reserves settles in a `finally`; a check that still is not settled after
# IN_FLIGHT_SECONDS stops holding room. That is far past any credential check:
# each of its statements is cut at the database's statement timeout.
IN_FLIGHT_SECONDS = 300.0
_in_flight: dict[tuple[str, ...], dict[int, float]] = {}
_next_attempt = itertools.count()

# The wait answered when the window still has room but checks in flight fill
# it: they settle in about a request's time.
BUSY_RETRY_AFTER_SECONDS = 2


def _held(keys: tuple[str, ...], now: float) -> dict[int, float]:
    """The bucket's checks in flight, those past IN_FLIGHT_SECONDS dropped."""
    held = {
        n: began
        for n, began in _in_flight.get(keys, {}).items()
        if now - began < IN_FLIGHT_SECONDS
    }
    if held:
        _in_flight[keys] = held
    else:
        _in_flight.pop(keys, None)
    return held


@dataclass
class CredentialAttempt:
    """One credential check in flight, holding room in its bucket until it is
    settled. Settled once; a second settle does nothing."""

    limits: tuple[RateLimitItem, ...]
    keys: tuple[str, ...]
    number: int
    strategy: RateLimiter
    settled: bool = field(default=False, init=False)

    def settle(self, *, refused: bool) -> None:
        """End the check: a refusal is counted in every part of the limit's
        window, whether or not its room was still held; a credential not
        refused leaves no trace."""
        if self.settled:
            return
        self.settled = True
        held = _in_flight.get(self.keys, {})
        held.pop(self.number, None)
        if not held:
            _in_flight.pop(self.keys, None)
        if refused:
            for limit in self.limits:
                self.strategy.hit(limit, *self.keys)
        _wake_next(self.keys)


def _reserve(
    keys: tuple[str, ...], limits: tuple[RateLimitItem, ...], strategy: RateLimiter
) -> CredentialAttempt | int:
    """Hold room for one credential check under `keys`, in every part of
    `limits`, before the credential is read.

    Returns the attempt, to `settle()` once the credential is checked, or the
    seconds to wait (holding nothing): until the window ends when its refusals
    alone spend a part of the limit, else BUSY_RETRY_AFTER_SECONDS when checks
    in flight fill the room left.
    """
    now = time.monotonic()
    held = _held(keys, now)
    spent: list[int] = []
    busy = False
    for limit in limits:
        reset_time, remaining = strategy.get_window_stats(limit, *keys)
        if remaining <= 0:
            # A window that ended since the last refusal has a reset time
            # already past, so the wait is at least a second.
            spent.append(max(1, int(reset_time - time.time())))
        elif remaining <= len(held):
            busy = True
    if spent:
        return max(spent)
    if busy:
        return BUSY_RETRY_AFTER_SECONDS
    number = next(_next_attempt)
    held[number] = now
    _in_flight[keys] = held
    return CredentialAttempt(limits=limits, keys=keys, number=number, strategy=strategy)


def _reserve_refusal_count(keys: tuple[str, ...]) -> CredentialAttempt | int:
    """Hold room for one credential check under `keys` in the registration limit
    (see `_reserve`)."""
    return _reserve(keys, tuple(parse_many(registration_rate_limit())), limiter.limiter)


# Requests waiting for room held by checks in flight, per bucket, first come
# first served (`KeyedLimiter.reserve`). A settled check wakes the first; one
# that is let through, or leaves, wakes the next.
_waiting: dict[tuple[str, ...], deque[asyncio.Future[None]]] = {}

# How long a request waits for that room, and in all for an API token's turn, the room
# and the lookup (`TokenGate`): longer than a check waits for a database connection
# (30 s) and runs its statements, each cut at 5 s, and shorter than nginx waits for an
# answer (60 s). A database slower than that for several rounds of checks can still
# make it run out.
CREDENTIAL_WAIT_SECONDS = 45.0


def _wake_next(keys: tuple[str, ...]) -> None:
    """Wake the first request waiting on the bucket, if any."""
    for turn in _waiting.get(keys, ()):
        if not turn.done():
            turn.set_result(None)
            return


def reserve_pending_heartbeat_attempt(
    client: str, agent_id: UUID
) -> CredentialAttempt | int:
    """Hold room for one credential check on pending `agent_id`'s heartbeat
    from `client` (see `_reserve_refusal_count`)."""
    return _reserve_refusal_count(
        (_HEARTBEAT_PENDING_REFUSALS, rate_limit_client(client), str(agent_id))
    )


def reserve_key_recovery_attempt(client: str) -> CredentialAttempt | int:
    """Hold room for one key recovery's credential checks from `client` (see
    `_reserve_refusal_count`)."""
    return _reserve_refusal_count((_KEY_RECOVERY_REFUSALS, rate_limit_client(client)))


def buckets_in_flight() -> int:
    """How many buckets hold a check in flight now."""
    return len(_in_flight)


def reset_in_flight() -> None:
    """Forget every check in flight, as `limiter.reset()` forgets the counts."""
    _in_flight.clear()
    _waiting.clear()


class KeyedLimiter:
    """A per-key count for a surface this limiter cannot decorate, such as the /mcp mount.

    Port of LuxWX's `KeyedLimiter`. Every part of a multi-part limit
    (`300/minute;1000/hour`) holds, as slowapi's decorators hold them. Each call
    counts one request in every part and answers in the same step, with no await
    between, so a concurrent burst cannot slip past the limit before it is counted.
    LuxSwirl's limiter keeps its counts in process memory, and so does this.

    `by_address`: its clients are addresses, counted as `rate_limit_client` names them.
    """

    def __init__(self, limit: str, *, by_address: bool = False) -> None:
        self._client = rate_limit_client if by_address else str
        self.limits = tuple(parse_many(check_rate_limit(limit)))
        self.storage = MemoryStorage()
        self.strategy = FixedWindowRateLimiter(self.storage)

    def _wait(self, spent: list[RateLimitItem], surface: str, client: str) -> int:
        """Seconds until every spent part has room: the longest of their waits.

        A window that ended since the refused count has a reset time already
        past, so the wait is at least a second.
        """
        return max(
            max(
                1,
                int(
                    self.strategy.get_window_stats(limit, surface, client).reset_time
                    - time.time()
                ),
            )
            for limit in spent
        )

    def retry_after(self, surface: str, client: str) -> int | None:
        """Count one request in every part; seconds to wait when any part is
        over its limit (and then the count is given back), None while all are under.
        """
        client = self._client(client)
        spent = [
            limit
            for limit in self.limits
            if not self.strategy.hit(limit, surface, client)
        ]
        if not spent:
            return None
        for limit in self.limits:
            key = limit.key_for(surface, client)
            if self.storage.get(key) > 0:
                self.storage.incr(key, limit.get_expiry(), amount=-1)
        return self._wait(spent, surface, client)

    def over_limit(self, surface: str, client: str) -> int | None:
        """Seconds to wait when `client` is already at the limit of any part;
        None while under every part. Counts nothing.
        """
        client = self._client(client)
        spent = [
            limit
            for limit in self.limits
            if not self.strategy.test(limit, surface, client)
        ]
        if not spent:
            return None
        return self._wait(spent, surface, client)

    async def reserve(self, surface: str, client: str) -> CredentialAttempt | int:
        """Hold room for one of `client`'s credential checks before the credential
        is read, for a limit on refused credentials: checks sent at once cannot all
        pass a count none of them has made yet.

        Returns the attempt, to `settle()` once the credential is checked (only a
        refusal is counted), or the seconds to wait when `client` is at the limit.
        While checks in flight fill the room left, the request waits for them
        instead of being refused, so right credentials sent at once are all let
        through; past CREDENTIAL_WAIT_SECONDS it is told BUSY_RETRY_AFTER_SECONDS.
        """
        keys = (surface, self._client(client))
        answer = self._judge(keys, queued=False)
        if answer is not None:
            return answer
        turns = _waiting.setdefault(keys, deque())
        turn = asyncio.get_running_loop().create_future()
        turns.append(turn)
        try:
            async with asyncio.timeout(CREDENTIAL_WAIT_SECONDS):
                while True:
                    await turn
                    answer = self._judge(keys, queued=True)
                    if answer is not None:
                        return answer
                    # Still held: wait again, in the same place.
                    again = asyncio.get_running_loop().create_future()
                    turns[turns.index(turn)] = again
                    turn = again
        except TimeoutError:
            return BUSY_RETRY_AFTER_SECONDS
        finally:
            turns.remove(turn)
            if not turns and _waiting.get(keys) is turns:
                del _waiting[keys]
            _wake_next(keys)

    def _judge(
        self, keys: tuple[str, str], *, queued: bool
    ) -> CredentialAttempt | int | None:
        """The room held, the seconds to wait when the limit is spent, or None while
        checks in flight hold the room left, or others wait for it already."""
        spent = self.over_limit(*keys)
        if spent is not None:
            return spent
        if not queued and _waiting.get(keys):
            return None
        held = _reserve(keys, self.limits, self.strategy)
        return held if isinstance(held, CredentialAttempt) else None

    def count(self, surface: str, client: str) -> None:
        """Count one failure against `client`, in every part, when no attempt was
        reserved for it."""
        client = self._client(client)
        for limit in self.limits:
            self.strategy.hit(limit, surface, client)

    def reset(self) -> None:
        """Forget every count (the test suite's reset, as `limiter.reset()`)."""
        self.storage.reset()


@dataclass
class _Turn:
    """The uses of one credential, one at a time in the order they came: the one whose
    turn it is and those that wait."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    uses: set[object] = field(default_factory=set)


class KnownCredentials:
    """The credentials a surface has let through, so that one of them is told from a
    guess before it is looked up. Known is not accepted: each is looked up at every
    use, one use at a time (`turn`), and forgotten once refused. Only digests are kept,
    of each holder's `each` used last: nobody's push out another's. One that was never
    let through is kept while it is in use, and no longer.
    """

    def __init__(self, each: int) -> None:
        self._each = each
        self._known: dict[bytes, UUID] = {}
        self._of: dict[UUID, OrderedDict[bytes, None]] = {}
        self._turns: dict[bytes, _Turn] = {}

    @staticmethod
    def _digest(credential: str) -> bytes:
        return hashlib.sha256(b"known:" + credential.encode("utf-8")).digest()

    def __contains__(self, credential: str) -> bool:
        return self._digest(credential) in self._known

    def token_id_of(self, credential: str) -> UUID | None:
        """The id `credential` was let through as, or None when it is not known."""
        return self._known.get(self._digest(credential))

    @asynccontextmanager
    async def turn(self, credential: str) -> AsyncIterator[None]:
        """Wait until the uses of `credential` before this one are over, known or not;
        those after wait until this one is."""
        digest = self._digest(credential)
        turn = self._turns.setdefault(digest, _Turn())
        use = object()
        turn.uses.add(use)
        try:
            async with turn.lock:
                yield
        finally:
            turn.uses.discard(use)
            if not turn.uses:
                del self._turns[digest]

    def add(self, credential: str, holder: UUID, token_id: UUID) -> None:
        digest = self._digest(credential)
        self._known[digest] = token_id
        held = self._of.setdefault(holder, OrderedDict())
        held[digest] = None
        held.move_to_end(digest)
        if len(held) > self._each:
            oldest, _ = held.popitem(last=False)
            self._known.pop(oldest, None)

    def forget(self, credential: str) -> None:
        digest = self._digest(credential)
        if self._known.pop(digest, None) is None:
            return
        for holder, held in self._of.items():
            if digest in held:
                del held[digest]
                if not held:
                    del self._of[holder]
                return

    def held(self) -> tuple[int, int]:
        """How many credentials are known, and how many are in use now."""
        return len(self._known), len(self._turns)

    def reset(self) -> None:
        """Forget every one (the test suite's reset). One in use keeps its turn."""
        self._known.clear()
        self._of.clear()


# Failed credentials one client may present per minute on a credential surface that is
# not a route this limiter can decorate (the /mcp mount authenticates in its own ASGI
# middleware). Only a refused token counts; a client at the limit is refused before
# its token is looked up, and each lookup holds room until it is known (`reserve`).
credential_attempts = KeyedLimiter("10/minute", by_address=True)
# The API tokens /mcp has let through since this process started: of each user, more
# than the live ones they may hold.
mcp_known_tokens = KnownCredentials(each=50)
# Those the admin API has let through. Each surface keeps its own: a token not seen yet
# can wait at /mcp for the room its address's wrong ones hold, and must not keep its
# requests to the admin API waiting meanwhile.
admin_known_tokens = KnownCredentials(each=50)
# Requests one API token may make over the whole admin API, whatever route each names
# and whatever it is answered. The routes' own decorators count only a request that
# passed its dependencies, each route apart; they stay for the stricter ones.
admin_token_calls = KeyedLimiter(settings.security.admin_api_rate_limit)
# Requests one API token may make over /mcp: the admin API's own budget, every part
# of it, read once at import as the admin routers' decorators read it.
mcp_token_calls = KeyedLimiter(settings.security.admin_api_rate_limit)
# Password resets one API token may make over /mcp: the admin API route's own limit.
mcp_password_resets = KeyedLimiter(settings.security.password_reset_rate_limit)


# How many checks one user may ask an agent to run at once, a minute, over the web, the
# admin API and MCP together: each makes an agent connect somewhere.
CHECK_RUNS_A_MINUTE = 30
_check_runs = KeyedLimiter(f"{CHECK_RUNS_A_MINUTE}/minute")


def count_check_run(user_id: UUID) -> int | None:
    """Count one run asked for by a user; seconds to wait past the limit."""
    return _check_runs.retry_after("check-run", str(user_id))


# A heartbeat's address, a minute: how many calls one takes, each a stored result
# (a job calls once a run, and may try again), and how many wrong ones a client may
# try. Only wrong ones count against a client, so a guesser behind one address never
# keeps the jobs behind it from being heard.
PING_CALLS = 30
PING_GUESSES = 30
# How many failures' texts one address may have stored an hour: once a minute, as often
# as a job is ever due. The calls past it count, without their text: at every call's
# 4 KB, one leaked address would fill gigabytes before the results' retention ends.
PING_OUTPUTS = 60
# The same for the texts of good runs and notes, so they never cost a failure its own.
PING_NOTES = 60
# How many calls one group's key takes a minute, whatever names they give: each name has
# its own PING_CALLS besides. 200 machines whose jobs start, end and note something in the
# same minute stay well within it.
PING_GROUP_CALLS = 1_200
_ping_group_calls = KeyedLimiter(f"{PING_GROUP_CALLS}/minute")
_ping_calls = KeyedLimiter(f"{PING_CALLS}/minute")
_ping_guesses = KeyedLimiter(f"{PING_GUESSES}/minute", by_address=True)
_ping_outputs = KeyedLimiter(f"{PING_OUTPUTS}/hour")
_ping_notes = KeyedLimiter(f"{PING_NOTES}/hour")


def count_ping(token_digest: str) -> int | None:
    """Count one call of a heartbeat's address; seconds to wait past its limit."""
    return _ping_calls.retry_after("ping", token_digest)


def count_group_ping(key_digest: str, name: str) -> int | None:
    """Count one call of a heartbeat by its group's key; seconds to wait past the limit
    of that one, or of the key. The name's comes first, so one job gone wild spends
    nothing of what the others call with."""
    wait = _ping_calls.retry_after("ping-group", f"{key_digest}/{name}")
    if wait is None:
        wait = _ping_group_calls.retry_after("ping-group-key", key_digest)
    return wait


def may_keep_ping_output(token_digest: str) -> bool:
    """Count the text of one failed call of a heartbeat's address; whether it is
    within what is stored."""
    return _ping_outputs.retry_after("ping-output", token_digest) is None


def may_keep_ping_note(token_digest: str) -> bool:
    """Count the text of one call that is no failure; whether it is within what is
    stored."""
    return _ping_notes.retry_after("ping-note", token_digest) is None


def count_ping_guess(client: str) -> int | None:
    """Count one call of no heartbeat's address; seconds to wait past the limit."""
    return _ping_guesses.retry_after("ping-guess", client)


def reset_ping_limits() -> None:
    """Forget every count of the ping addresses."""
    _ping_calls.storage.reset()
    _ping_group_calls.storage.reset()
    _ping_guesses.storage.reset()
    _ping_outputs.storage.reset()
    _ping_notes.storage.reset()
