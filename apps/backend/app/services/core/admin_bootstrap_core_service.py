# luxarch:admin-bootstrap asset v15 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit admin-bootstrap`.
"""How the first admin comes to exist, and how a locked-out owner gets back in.

`luxarch --emit admin-bootstrap`. Drop this in at `app/services/core/admin_bootstrap_core_service.py`.
The standard it implements is `luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD`; read it first.

## The set (emit all of them; each carries its own marker)

| emit                         | lands at                                                   | layer  |
| ---------------------------- | ---------------------------------------------------------- | ------ |
| `admin-bootstrap`            | `app/services/core/admin_bootstrap_core_service.py` (this) | core   |
| `admin-bootstrap-crud`       | `app/crud/admin_bootstrap_crud.py`                         | crud   |
| `admin-bootstrap-view`       | `app/services/views/admin_bootstrap_view_service.py`       | view   |
| `admin-bootstrap-router`     | `app/web/routers/admin_bootstrap_router.py`                | router |
| `admin-bootstrap-cli`        | `app/cli.py`                                               | owner  |
| `admin-bootstrap-form`       | `app/templates/web/partials/admin_setup_form.html`         | markup |

Wiring, four lines in code you own:

- the app's lifespan awaits `bootstrap_on_startup()` from `app.cli` (it owns its own transaction:
  list `app/cli.py` in `[allowlist].non_request_files`);
- the app includes `admin_bootstrap_router.router`;
- the login handler signs in through `AdminBootstrapCoreService().sign_in(db, login, password,
  client=request.client.host if request.client else "",
  device=request.cookies.get(DEVICE_COOKIE_NAME))` and issues the session only when it returns a
  user, calls `AdminBootstrapViewService().set_device_cookie(response, user)` on that response
  (and so does the handler that signs a user in again after a password change), then sends that
  user to `AdminBootstrapViewService().login_destination(...)`; the login page goes to
  `login_page_redirect(...)` while there are no users;
- the app's authentication redirects every request to `forced_change_redirect(...)` when it returns a
  path (v3), so a seeded or reset account reaches only the change form and logout.

The sign-in is `sign_in` (v11), and only it: the login handler calls it and issues the session only
on the user it returns, in the same request transaction. See its docstring.

## What runs, in order

1. **Startup.** Inside one transaction, under a lock: if the user table has ANY row, nothing is
   seeded, the setup token is discarded, and the log says so. Otherwise the seed runs if
   `INITIAL_ADMIN_EMAIL` (or `INITIAL_ADMIN_USERNAME`, per LOGIN_KIND) and `INITIAL_ADMIN_PASSWORD` (or `INITIAL_ADMIN_PASSWORD_FILE`, for Docker
   secrets) are set: the admin is created with `must_change_password` set. A missing, partial or
   rejected seed never stops startup. It logs why and opens `/setup` instead, with a one-time token
   printed in the log.
2. **`/setup`.** Exists only while there are zero users (404 afterwards). It re-checks that under
   the same lock, inside the transaction that creates the admin, and compares the submitted token
   in constant time. The route is rate-limited.
3. **Recovery.** `docker compose exec app python -m app.cli reset-password <login>` prints a random
   temporary password once and sets `must_change_password`. Shell access is the proof of ownership;
   there is no email dependency.
4. **Sign-in.** `login_destination` sends a user whose `must_change_password` is set to the change
   form before anything else, and the app's authentication calls `forced_change_redirect` on every
   request so that user reaches nothing else until they change it.

v3, from adopters' adversarial passes: the app's own password policy is consulted
(`password_policy_problem`), a change to the current password is refused, a password the hasher
refuses (bcrypt past 72 bytes) is a policy error on `/setup` and a change, not a 500, a login longer
than 254 characters is refused before it reaches a column, every password set ends the user's
sessions (the crud's `_end_sessions`; a user's own change signs them in again with a fresh cookie),
and `/setup` no longer deletes the token inside its transaction: a commit that failed left `/setup`
open with no token that worked. The token is discarded once the transaction that created the admin
commits, and wherever users are seen to exist (`setup_open`).
The forced change is enforced on every request by the view's `forced_change_redirect`, called from
the app's authentication, not only at the login redirect.

Text UTF-8 cannot encode (a lone surrogate) is refused as the wrong value of its field, never raised
as an encoding error. A client reaches one by naming a form charset (`charset=unicode_escape`), the
environment and the command line through bytes that are not UTF-8. A setup token holding one is a
wrong token (403, `admin_setup_token_refused`), a login or password holding one is a policy error,
a current password holding one is wrong, and a seed file that is not UTF-8 is a rejected seed. A
login the database's driver cannot bind (a lone surrogate; NUL on PostgreSQL, which SQLite
stores) signs in as nobody, and the forced-change check fails closed on it. A new login (the seed, `/setup`) holding any control character
(NUL, which PostgreSQL refuses in text, a newline) is a policy error, and a password the hasher refuses to CHECK
(bcrypt past 72 bytes) is a wrong current password or a refused new one, as one it refuses to hash
is. A seed file written with a byte-order mark seeds the login after it.

The setup token file is trusted only as this process's own private file: a regular file, not a
link, a pipe or a directory, owned by its user, unreadable by others. While one that is not (another
local user planted it in a shared temp directory before first boot) holds the path, `/setup`
refuses every token and the log says `admin_setup_token_unavailable`, with the path and what to
do: remove a file that is not this process's own, or move `SETUP_TOKEN_FILE` off a filesystem
without hard links.

Every password set (a recovery reset, a change) reads the user's row through the crud's
`get_by_login_for_update`, which locks it until the caller's transaction ends, so two sets never
interleave; hashing and checking a password run on a worker thread, off the event loop.

v5: a change's current-password check runs under a lockout (`current_password_attempt` before the
comparison, `current_password_verified` after a match; EDIT THIS points both at the login's own
counter). Without it, whoever held a stolen session cookie could guess the password without limit,
and the right guess both changed it and ended the owner's other sign-ins. A locked login raises
`CurrentPasswordLockedError`, a `CurrentPasswordError` whose message is safe to show.

v9: the login policy is public (`login_policy_problem`), so an app's own user forms hold a new or
renamed login to the policy the seed and `/setup` enforce.

v11: the sign-in is the asset's (`sign_in`). Each app wrote its own, and one that checked the password
on an unlocked read kept its session through a recovery reset. The crud's unlocked read is renamed
`get_by_login_unlocked_not_for_sign_in`, so no sign-in path is left to pick but this one.

v13: the sign-in throttle gives each account one schedule. v12 pulled every slot in to
`SIGN_IN_MAX_DELAY_SECONDS` ahead, so concurrent guesses were all checked within it; an attempt
whose slot lands past that horizon is now refused unchecked (`sign_in` returns None). Its delay
doubled without bound and overflowed after about a thousand attempts on one key (every sign-in for
that account then raised); the doubling stops at the cap. A cancelled attempt gave the key's next
slot back, so a reserved-and-abandoned decoy let the next guess through at once; it keeps its slot.
The right password clears its key before the locked re-read, so no EDIT THIS code runs between the
lock and the caller's issue.

v14: the sign-in schedule is per account AND client address (`sign_in(..., client=)`). With one
schedule per account, any bound on checks is a bound a guesser spends for everyone: one caller
sending about a guess every `SIGN_IN_MAX_DELAY_SECONDS` kept the owner's right password refused
unchecked. Each address now fills only its own schedule.

v15: an IPv6 address counts by its /48, and a login that passes `device=` runs OWASP's
device-cookie protocol: every client without a device cookie for the account shares one count and
lockout of SIGN_IN_ACCOUNT_MAX_FAILURES (NIST SP 800-63B-4 §3.2.2), and a browser the account signed
in from holds a signed cookie that the lockout never refuses. A /64 bucket gave one caller holding a
/48 (one customer's assignment, RIPE document 690) 65,536 schedules on one account, and K addresses
of any kind gave K budgets without bound. The owner's trust is the cookie the browser holds, not
this process's memory, so it survives restarts, other workers and password changes.

What is deliberately absent: an environment password applied on every boot. Once a user exists the
database is authoritative. Re-applying the environment silently reverts the owner's own change.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import ipaddress
import logging
import math
import os
import re
import secrets
import stat
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

# isort: split
# --- EDIT THIS: the crud module and your password hashing (fleet homes shown).
from app.crud import admin_bootstrap_crud
from app.services.core.password_core_service import (
    PasswordCoreService,
    normalized_password,
)

get_password_hash = PasswordCoreService.hash_password
verify_password = PasswordCoreService.verify_password

logger = logging.getLogger(__name__)

# --- EDIT THIS: the shortest password the seed, /setup and a change accept.
MIN_PASSWORD_LENGTH = 12


# --- EDIT THIS: the app's own password policy, after the length check: a message for a password it
# refuses, "" for one it accepts. Point it at the rules every later change of the account must meet,
# so the first admin (the most privileged account) cannot be created with a password they refuse.
async def password_policy_problem(db: AsyncSession, password: str) -> str:
    # The length check above counts the password as typed; the form hashed is
    # its NFC form, which a password typed decomposed shortens.
    if len(normalized_password(password)) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters long"
    _valid, problem = await PasswordCoreService.validate_password_complexity(
        db, password
    )
    return problem


# --- EDIT THIS: the lockout on a change's current-password check, so a stolen session cannot guess
# the password it would change. `current_password_attempt` counts one check BEFORE the password is
# compared and returns a message while the account is locked (the change is refused unchecked), ""
# to go on; `current_password_verified` runs once the current password matched. Both get the login
# the caller named and the account's stored hash: count per ACCOUNT, never per spelling of the
# login (a case-insensitive lookup reaches one row through many spellings). The default keeps its
# own count in this process (CHANGE_ATTEMPTS checks per CHANGE_WINDOW_SECONDS), keyed on the stored
# hash, so a recovery reset (a new hash) starts a fresh count. Point both at the counter your
# login's lockout keeps for that user, so the two share one threshold and every worker sees it.
# `current_password_attempt` runs BEFORE the change locks the user's row. A count written through
# `db` is in the request's transaction, and a wrong guess raises: if that reaches `get_db`, the
# rollback takes the count with it and the account never locks. So either count in a transaction of
# your own that commits here, as a login's lockout does to survive its own raised error, or catch
# the refusal in the view, inside the request, and test that it locks.
# `current_password_verified` runs AFTER the lock, while the change holds the row (and on SQLite the
# database's write lock): clear the count through `db`, in the request's transaction. A transaction
# of its own would wait on this one, which is waiting on it.
CHANGE_ATTEMPTS = 5
CHANGE_WINDOW_SECONDS = 900.0


# --- EDIT THIS: the default change counter's store, this process's memory (account's stored hash ->
# monotonic times of its checks). Replace it with your shared store (the database, a cache).
_change_checks: dict[str, list[float]] = {}


# --- EDIT THIS: count one change check; a message while the account is locked, "" to go on.
async def current_password_attempt(db: AsyncSession, login: str, stored: str) -> str:
    now = time.monotonic()
    recent = [
        t for t in _change_checks.get(stored, []) if now - t < CHANGE_WINDOW_SECONDS
    ]
    if len(recent) >= CHANGE_ATTEMPTS:
        _change_checks[stored] = recent
        return "too many wrong current passwords: try again later"
    _change_checks[stored] = [*recent, now]
    return ""


# --- EDIT THIS: the current password matched: clear the account's count.
async def current_password_verified(db: AsyncSession, login: str, stored: str) -> None:
    _change_checks.pop(stored, None)


# --- EDIT THIS: the sign-in throttle (v13), its own counter, separate from the change's: failed
# sign-ins never refuse a signed-in owner's change. It never locks an account. Each attempt RESERVES
# a slot for its key before its password is checked: the first SIGN_IN_FREE_ATTEMPTS in
# SIGN_IN_WINDOW_SECONDS go at once, and each one after waits SIGN_IN_DELAY_SECONDS more than the
# one before it (doubling, at most SIGN_IN_MAX_DELAY_SECONDS). Each key has one schedule: an attempt
# whose slot would land more than SIGN_IN_MAX_DELAY_SECONDS ahead is refused unchecked and books
# nothing, so no attempt waits longer than that, and a burst of concurrent guesses from one address
# gets no more checks than the same guesses sent one by one. The key is per account AND client
# address (`sign_in`'s `client`, an IPv6 address by its /48, one customer's assignment under
# RIPE document 690; text that is no address, such as a host with its port, is one shared bucket), so a
# guesser fills only their own address's schedule. The budget per account and address: the free
# attempts, then about one check per SIGN_IN_MAX_DELAY_SECONDS (with the defaults, about 39 checks
# in the first 15 minutes, then 2 a minute). A login that passes `device=` (the request's
# DEVICE_COOKIE_NAME cookie, None when it has none) also runs OWASP's device-cookie protocol
# ("Slow Down Online Guessing Attacks with Device Cookies": "issue a special 'device' cookie to every
# client (browser) when it is used to successfully authenticate a user", to "Distinguish between
# known/trusted and unknown/untrusted clients", "Establish universal temporary lockouts for all
# untrusted clients", "Lockout trusted clients individually"). A client is trusted when it presents a
# device cookie this app signed for this account (`device_cookie`: the account's id, a random nonce
# and its issue time, HMAC-signed under a key derived from `device_cookie_secret`), younger than
# DEVICE_COOKIE_MAX_AGE_SECONDS and issued after the account's `devices_valid_after` (the crud's
# cut-off of its own, which only a password set moves: a recovery reset or a change revokes every
# device cookie the account had, so whoever held one before the reset holds nothing after it; a
# logout revokes none). A cookie is minted strictly after that cut-off, so the browser a change
# signs in again is trusted by the cookie the change's handler sets. Every untrusted
# client of the account shares ONE count of failed attempts (OWASP: "Register a failed
# authentication attempt"): after SIGN_IN_ACCOUNT_MAX_FAILURES failures within
# SIGN_IN_ACCOUNT_WINDOW_SECONDS, untrusted clients are refused unchecked until
# SIGN_IN_ACCOUNT_WINDOW_SECONDS after the failure that armed it (OWASP: "lockout ALL authentication
# attempts from untrusted clients for this specific user until now() + T"; NIST SP 800-63B-4 §3.2.2:
# "the verifier SHALL limit consecutive failed authentication attempts using a specific authenticator
# on a single subscriber account to no more than 100"). Only a failure counts: the right password is
# never the attempt that locks the account. Attempts being checked are held against the count while
# they run, so a burst of concurrent guesses gets no more checks than the same guesses one by one. A
# refused attempt is not counted and does not move that end, so a guesser cannot keep the lockout
# armed with one guess a day. Each trusted cookie has its own count and lockout of the same size and
# is exempt from the per-address schedules too: neither the account's untrusted lockout nor a
# neighbour on the owner's /48 or NAT refuses a browser the owner signed in from (ASVS 5.0.0 6.1.1:
# controls must "prevent malicious account lockout"), across restarts and workers, because the trust
# is the cookie the client holds. A recovery reset gets the owner in on a new browser while the
# untrusted lockout runs: OWASP's remedy for "DoS for specific account" is to trust a client that
# proves the user holds the recovery channel ("Issue a valid device cookie after visiting password
# reset link"), and here the recovery channel is the reset's temporary password
# (`reset_password`: RECOVERY_PASSWORD_PREFIX and 120 random bits). While the account must change
# its password, a password of that shape is checked through the untrusted lockout (the per-address
# schedule still applies), and on a match the login sets the device cookie it mints like any other.
# A guess at 120 random bits needs no lockout (NIST SP 800-63B-4 §3.1.2.2 asks rate limiting of
# look-up secrets only "shorter than the minimum security strength ... (i.e., 112 bits"). A seeded
# first password matches that shape only if the operator wrote it so. A sign-in clears the account's untrusted count (the lockout
# runs to its end) and the cookie it came with; the login sets the new cookie `device_cookie` mints
# (OWASP: "Issuing a new device cookie after each successful authentication"). The counts live in this process's memory: a
# restart or N workers give a guesser at most one more SIGN_IN_ACCOUNT_MAX_FAILURES per restart and
# per worker, a bounded total (ADR-009 LOW-LIKELIHOOD at the fleet's scale), and never refuse the
# owner, whose trust is client-held. Only accounts and valid cookies are counted, so guesses on
# logins that do not exist can never evict an account's count. A login that does not pass `device=`
# keeps the per-address schedules alone (no account count). Without a `client` the account has one
# schedule for every sender, which one guesser can keep full (`fw.admin_bootstrap_safe` reds a login
# that does not pass it). The right password clears its key
# (before the row is locked, so a shared store's clear runs outside the lock the caller's issue
# relies on). The key (`sign_in_reserve`'s `key`) is the account's id and the first
# characters of its stored hash's SHA-256 for a known login, the login as the crud's `login_key`
# reads it (as the lookup compares it) for an unknown one, and one
# shared bucket for a login too long for the login policy or one the database cannot bind: a recovery
# reset (a new hash) gives the account a new key in every process, the CLI's included. The address
# follows as `|<address>`. The default store is this process's memory, bounded (expired keys are
# swept on each reservation, and past SIGN_IN_MAX_KEYS the oldest keys go, unknown logins' first,
# never the one reserving: an evicted key restarts only that account and address's schedule, and
# evicting one takes SIGN_IN_MAX_KEYS newer keys, each a throttled request). An attempt whose client goes away while it waits keeps its slot
# (`sign_in_released`): giving it back let a reserved-and-abandoned decoy pull the next guess in. Point
# `sign_in_reserve`, `sign_in_released` and `sign_in_cleared` at a store every worker shares (the
# database, a cache) to throttle across workers; a shared `sign_in_reserve` returns a wait above
# SIGN_IN_MAX_DELAY_SECONDS, booking nothing, for an attempt it refuses.
# LuxSwirl: no attempt is ever delayed. Its guesses are limited by the account
# lockout (AuthCoreService, security.max_failed_attempts), which refuses an
# unknown, a locked and a wrong login alike. The throttle here is keyed on a
# real account and reached only for one, so any delay it added would be heard
# on real usernames alone and tell a guesser which exist. The account lockout
# below is never reached for the same reason: it refuses a real account without
# a password check, so its answer would be faster than an unknown one's, and an
# outsider's failures would refuse the owner on every new browser in a way the
# admin's reset and unlock cannot end.
SIGN_IN_FREE_ATTEMPTS = 1_000_000_000
SIGN_IN_WINDOW_SECONDS = 900.0
SIGN_IN_DELAY_SECONDS = 1.0
SIGN_IN_MAX_DELAY_SECONDS = 2.0
SIGN_IN_MAX_KEYS = 10_000
SIGN_IN_ACCOUNT_MAX_FAILURES = 1_000_000_000
SIGN_IN_ACCOUNT_WINDOW_SECONDS = 86_400.0
# The device cookie: its name (`__Host-`: Secure, path /, no Domain), and how long a browser stays
# trusted after its last sign-in (OWASP names no figure; 90 days is this asset's choice).
DEVICE_COOKIE_NAME = "__Host-sign_in_device"
DEVICE_COOKIE_MAX_AGE_SECONDS = 90 * 86_400
# A recovery reset's temporary password: this prefix, then 20 URL-safe characters (120 random bits).
RECOVERY_PASSWORD_PREFIX = "recovery-"
_RECOVERY_SHAPE = re.compile(
    rf"{re.escape(RECOVERY_PASSWORD_PREFIX)}[A-Za-z0-9_-]{{20}}"
)


class _NoDevice(StrEnum):
    """`sign_in`'s `device` when the login passes none: a login that does not run the protocol."""

    NONE = "no-device"


_NO_DEVICE = _NoDevice.NONE


def _client_bucket(client: str) -> str:
    """The throttle's address part: an IPv6 address by its /48 (RIPE document 690: "/48 and /56 are the
    recommended prefix assignment sizes for end customers", so one customer holds a whole /48),
    any other address as given, and anything that is not an address (empty, a host with its port, a
    name) as one shared `-` bucket: text that changes per connection must never mint a fresh
    schedule for each guess."""
    try:
        addr = ipaddress.ip_address(client.strip())
    except ValueError:
        return "-"
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:  # ::ffff:a.b.c.d is the IPv4 client a.b.c.d
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/48", strict=False))
    return str(addr)


def _sign_in_gap(count: float) -> float:
    """How much later than the attempt numbered `count` the next one for its key may be checked."""
    over = count - SIGN_IN_FREE_ATTEMPTS
    if over <= 0:
        return 0.0
    # the doubling stops long before a float's range ends: `2.0 ** 1024` raises OverflowError
    gap: float = min(
        SIGN_IN_DELAY_SECONDS * 2.0 ** min(over - 1, 1000), SIGN_IN_MAX_DELAY_SECONDS
    )
    return gap


# --- EDIT THIS: the default sign-in store, this process's memory, oldest use first: key ->
# [attempts in the window, the next free slot, the last attempt] (monotonic times).
_sign_in_failures: dict[str, list[float]] = {}


# --- EDIT THIS: reserve this attempt's slot for `key` and return the seconds to wait for it; past
# SIGN_IN_MAX_DELAY_SECONDS ahead, book nothing and return the wait, which refuses the attempt.
async def sign_in_reserve(db: AsyncSession, key: str) -> float:
    now = time.monotonic()
    while (
        _sign_in_failures
    ):  # oldest first: drop the keys whose last attempt left the window
        oldest = next(iter(_sign_in_failures))
        if now - _sign_in_failures[oldest][2] < SIGN_IN_WINDOW_SECONDS:
            break
        del _sign_in_failures[oldest]
    count, next_free, _last = _sign_in_failures.pop(key, [0.0, now, now])
    slot = max(now, next_free)
    if slot - now > SIGN_IN_MAX_DELAY_SECONDS:
        # past the horizon: refused, and it books nothing, so guesses never queue the owner further
        _sign_in_failures[key] = [count, next_free, now]
        return slot - now
    count += 1
    _sign_in_failures[key] = [count, slot + _sign_in_gap(count), now]
    excess = len(_sign_in_failures) - SIGN_IN_MAX_KEYS
    if (
        excess > 0
    ):  # oldest first, unknown logins' keys before accounts', never this one
        others = [k for k in _sign_in_failures if k != key]
        spare = [k for k in others if not k.startswith("user:")] + [
            k for k in others if k.startswith("user:")
        ]
        for k in spare[:excess]:
            del _sign_in_failures[k]
    return slot - now


# --- EDIT THIS: an attempt for `key` gave up while it waited (its client went away). It keeps its
# slot: the schedule cannot tell which booking was this one's, and moving the key's next slot back let
# a reserved-and-abandoned decoy send the next guess through with no wait. The horizon already keeps
# abandoned slots from queueing the owner.
async def sign_in_released(db: AsyncSession, key: str) -> None:
    return None


# --- EDIT THIS: `key` signed in: clear its count.
async def sign_in_cleared(db: AsyncSession, key: str) -> None:
    _sign_in_failures.pop(key, None)


# --- EDIT THIS: the default store of the device-cookie protocol's counts: this process's memory.
# Its keys are `account:<id>` (every untrusted client of one account) and `device:<nonce>` (one
# trusted cookie), so only real accounts and cookies this app signed are counted, never a login that
# does not exist. Entries whose window and lockout have both ended, with no attempt running, are
# swept on each reservation. key -> [failures in the window, when the window began, when the
# lockout ends, attempts being checked] (monotonic times).
_sign_in_counts: dict[str, list[float]] = {}


def _count_entry(key: str, now: float) -> list[float]:
    for k in [
        k
        for k, (_n, began, until, running) in _sign_in_counts.items()
        if now - began >= SIGN_IN_ACCOUNT_WINDOW_SECONDS
        and until <= now
        and running <= 0
    ]:
        del _sign_in_counts[k]
    entry = _sign_in_counts.setdefault(key, [0.0, now, 0.0, 0.0])
    if now - entry[1] >= SIGN_IN_ACCOUNT_WINDOW_SECONDS:  # a new window
        entry[0], entry[1] = 0.0, now
    return entry


# --- EDIT THIS: whether an attempt on `key` may be checked, holding it against the count while it
# runs. While the key's lockout runs it is refused and changes nothing, so no attempt moves the
# lockout's end; so is one that, with the attempts already running, could take the failures past
# SIGN_IN_ACCOUNT_MAX_FAILURES.
async def sign_in_count_reserve(db: AsyncSession, key: str) -> bool:
    now = time.monotonic()
    entry = _count_entry(key, now)
    if entry[2] > now or entry[0] + entry[3] >= SIGN_IN_ACCOUNT_MAX_FAILURES:
        return False
    entry[3] += 1
    return True


# --- EDIT THIS: an attempt on `key` that `sign_in_count_reserve` let through failed (a wrong
# password, or its client went away while it waited): count it, and the
# SIGN_IN_ACCOUNT_MAX_FAILURES-th failure of a window starts a lockout that ends
# SIGN_IN_ACCOUNT_WINDOW_SECONDS later.
async def sign_in_count_failed(db: AsyncSession, key: str) -> None:
    now = time.monotonic()
    entry = _count_entry(key, now)
    entry[3] = max(0.0, entry[3] - 1)
    entry[0] += 1
    if entry[0] >= SIGN_IN_ACCOUNT_MAX_FAILURES:
        entry[2] = now + SIGN_IN_ACCOUNT_WINDOW_SECONDS


# --- EDIT THIS: an attempt on `key` that `sign_in_count_reserve` let through ended without a check
# (the per-address schedule refused it) or signed in: it is no longer held against the count.
async def sign_in_count_released(db: AsyncSession, key: str) -> None:
    entry = _count_entry(key, time.monotonic())
    entry[3] = max(0.0, entry[3] - 1)


# --- EDIT THIS: the account signed in: clear `key`'s failures. A lockout that runs keeps running.
async def sign_in_count_cleared(db: AsyncSession, key: str) -> None:
    now = time.monotonic()
    entry = _count_entry(key, now)
    entry[0], entry[1] = 0.0, now


# --- EDIT THIS: the secret device cookies are signed under: the app's own `settings.SECRET_KEY` (the
# fleet home, `app.core.config`), read when a cookie is signed or checked. An app whose secret setting
# has another name, or lives elsewhere, edits this one function to return it. Text shorter than 32
# characters, or a missing setting, turns device cookies off (none is issued, every client is
# untrusted) and is logged.
def device_cookie_secret() -> str:
    try:
        config = importlib.import_module("app.core.config")
    except ImportError:
        return ""
    settings = getattr(config, "settings", None)
    # LuxSwirl's one server secret: the field-encryption key, which every
    # server process holds. The core signs under a key derived from it for
    # device cookies alone, never under the encryption key itself.
    value = getattr(getattr(settings, "security", None), "field_encryption_key", "")
    reveal = getattr(value, "get_secret_value", None)
    return str(reveal() if callable(reveal) else value)


def _device_key() -> bytes | None:
    """The device cookies' signing key, derived for them alone, or None when the secret is unusable."""
    secret = device_cookie_secret()
    if not isinstance(secret, str) or len(secret) < 32:
        logger.warning(
            "sign_in_device_cookies_off",
            extra={"detail": "no secret of at least 32 characters"},
        )
        return None
    return hmac.new(
        secret.encode("utf-8"),
        b"luxarch admin-bootstrap device-cookie v1",
        hashlib.sha256,
    ).digest()


def _device_signature(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _device_nonce(
    device: str | None, account_id: object, valid_after: object
) -> str | None:
    """The nonce of `device` when it is a device cookie this app signed for `account_id`, younger
    than DEVICE_COOKIE_MAX_AGE_SECONDS and issued after `valid_after` (the account's last password
    set), else None (OWASP: "Validate that SIGNATURE == HMAC(secret-key, 'LOGIN,NONCE')", "Validate
    that LOGIN represents the user who is actually trying to authenticate"). Its issue time is in
    milliseconds."""
    if not isinstance(device, str) or len(device) > 512 or account_id is None:
        return None
    parts = device.split(".")
    if len(parts) != 4:
        return None
    who, nonce, issued, signature = parts
    key = _device_key()
    if key is None or not re.fullmatch(r"[0-9a-f]{64}", signature):
        return None
    if not hmac.compare_digest(
        signature, _device_signature(key, f"{who}.{nonce}.{issued}")
    ):
        return None
    if who != hashlib.sha256(str(account_id).encode()).hexdigest()[:32]:
        return None
    if not issued.isdigit() or not re.fullmatch(r"[A-Za-z0-9_-]{22,64}", nonce):
        return None
    issued_at = int(issued) / 1000
    age = time.time() - issued_at
    if age < -300 or age >= DEVICE_COOKIE_MAX_AGE_SECONDS:
        return None
    if valid_after is not None:
        after = _cut_off_seconds(valid_after)
        if after is None:
            return None  # a cut-off this function cannot read trusts no cookie
        if issued_at <= after:
            return None  # minted before the account's last password set: revoked
    return nonce


def _cut_off_seconds(valid_after: object) -> float | None:
    """The crud's `devices_valid_after` as epoch seconds (a naive timestamp is read as UTC), or None
    when there is none or it is not a timestamp."""
    if not isinstance(valid_after, datetime):
        return None
    after = (
        valid_after.replace(tzinfo=UTC) if valid_after.tzinfo is None else valid_after
    )
    return after.timestamp()


# --- EDIT THIS: whether a stored hash was made at an older cost (or another algorithm) and should be
# replaced on the next successful sign-in: passlib's `pwd_context.needs_update(stored)`, argon2's
# `PasswordHasher().check_needs_rehash(stored)`. False never rehashes.
def password_needs_rehash(stored: str) -> bool:
    return False


# --- EDIT THIS: where the one-time setup token lives while there are no users. Every worker in one
# container reads the same file, so whichever worker serves POST /setup knows the token in the log.
SETUP_TOKEN_FILE = Path(tempfile.gettempdir()) / "admin-setup-token"

# --- EDIT THIS: what a user signs in with, "email" or "username". It names the seed's login variable
# (INITIAL_ADMIN_EMAIL or INITIAL_ADMIN_USERNAME), the check a login must pass, and the setup form's
# field. v2: v1 hard-wired email, so an app whose users sign in by username could not adopt it unedited.
LOGIN_KIND = "username"

# The seed's inputs. The names are the standard's: one spelling fleet-wide.
SEED_LOGIN = f"INITIAL_ADMIN_{LOGIN_KIND.upper()}"
SEED_PASSWORD = "INITIAL_ADMIN_PASSWORD"
_LOGIN_SHAPE = {
    "email": re.compile(r"^[^@\s]+@[^@\s]+$"),
    "username": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$"),
}
# The longest address SMTP carries (RFC 5321): a longer login would overflow the user table's column
# inside the insert, and the failing statement's parameters (the hash among them) reach the log.
_MAX_LOGIN = 254


class BootstrapOutcome(StrEnum):
    USERS_EXIST = "users_exist"
    SEEDED = "seeded"
    SETUP = "setup"
    SEED_REJECTED = "seed_rejected"


@dataclass(frozen=True)
class BootstrapResult:
    """Which path startup took. `setup_token` is set only when `/setup` is open."""

    outcome: BootstrapOutcome
    detail: str
    setup_token: str | None = None


class SetupClosedError(Exception):
    """There is already a user: `/setup` does not exist."""


class SetupTokenError(Exception):
    """The submitted token is not the one in the server log."""


class PasswordPolicyError(ValueError):
    """A login or password the policy refuses. The message is safe to show."""


class UnknownUserError(LookupError):
    """No user signs in with that login."""


class CurrentPasswordError(ValueError):
    """The current password given for a change is wrong."""


class CurrentPasswordLockedError(CurrentPasswordError):
    """Too many wrong current passwords for this login: the change was refused unchecked. The
    message is safe to show."""


def _encodable(text: str) -> bool:
    """Whether UTF-8 can carry `text`: a lone surrogate is the one `str` it cannot. No column, hasher
    or stored token holds such text, so it is the wrong value of whatever field it was sent as."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _bindable(db: AsyncSession, text: str) -> bool:
    """Whether this database's driver can bind `text` as a query parameter: UTF-8 can encode it,
    and on PostgreSQL it holds no NUL (PostgreSQL refuses NUL in text; SQLite stores it). No row's
    login is anything else, so a login that cannot be bound is nobody's."""
    if not _encodable(text):
        return False
    return "\x00" not in text or db.get_bind().dialect.name != "postgresql"


def _env_value(name: str) -> tuple[str, str]:
    """(value, problem) for `name` or `<name>_FILE`. Both set is refused rather than guessed."""
    direct = os.environ.get(name, "").strip()
    path = os.environ.get(f"{name}_FILE", "").strip()
    if direct and path:
        return "", f"{name} and {name}_FILE are both set; set one"
    if not path:
        return direct, ""
    try:
        # utf-8-sig: an editor's byte-order mark is not part of the login or password
        return Path(path).read_text(encoding="utf-8-sig").strip(), ""
    except OSError as exc:
        return "", f"{name}_FILE ({path}) cannot be read: {exc.strerror}"
    except UnicodeDecodeError:
        return "", f"{name}_FILE ({path}) is not UTF-8 text"


def login_policy_problem(login: str) -> str:
    """The login policy the seed and `/setup` hold a new login to: a message for a login it refuses,
    "" for one it accepts. Public so that every other place the app creates or renames a login (an
    admin's user form, a sign-up) holds it to this one policy rather than a copy that drifts; an app
    that keeps logins stored before it adopted the policy calls it for new and renamed logins only."""
    shape = _LOGIN_SHAPE.get(LOGIN_KIND)
    if shape is None:
        return f"LOGIN_KIND is {LOGIN_KIND!r}, not 'email' or 'username'"
    if len(login) > _MAX_LOGIN:
        return f"the login is longer than {_MAX_LOGIN} characters"
    if not _encodable(login):
        return "the login holds a character UTF-8 cannot encode"
    if any(unicodedata.category(c) == "Cc" for c in login):
        return "the login holds a control character"
    if shape.match(login):
        return ""
    return (
        "the login is not an email address"
        if LOGIN_KIND == "email"
        else "the login is not a username (letters, digits, '.', '_' or '-', up to 64)"
    )


async def _password_problem(db: AsyncSession, password: str) -> str:
    if not _encodable(password):
        return "the password holds a character UTF-8 cannot encode"
    if "\x00" in password:  # bcrypt's key repeats: `g\\0g` hashes the same as `g`
        return "the password holds a NUL character"
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"the password is shorter than {MIN_PASSWORD_LENGTH} characters"
    return await password_policy_problem(db, password)


async def _hash(password: str) -> str:
    """`_hash_blocking` on a worker thread: a hash takes tens of milliseconds, and on the event loop
    every other request waits them out."""
    return await asyncio.to_thread(_hash_blocking, password)


async def _verified(password: str, stored: str) -> bool:
    """`_verified_blocking` on a worker thread, for the same reason as `_hash`."""
    return await asyncio.to_thread(_verified_blocking, password, stored)


def _hash_blocking(password: str) -> str:
    """The hash, or PasswordPolicyError when the hasher refuses the password (length, encoding)."""
    try:
        hashed: str = get_password_hash(password)
    except ValueError as exc:
        # Logged too: a hasher that cannot load refuses every password, and that must not read only
        # as the user's input.
        refused = type(exc).__qualname__
        logger.warning("password_hash_refused", extra={"error": refused})
        raise PasswordPolicyError(
            f"the password was refused by the hasher: {exc}"
        ) from None
    return hashed


# A hash of no one's password, made at import by the current hasher: an unknown login is checked
# against it, so it costs what a wrong password costs, the first one in a process included.
_DECOY_HASH = get_password_hash(secrets.token_urlsafe(16))


def _verified_blocking(password: str, stored: str) -> bool:
    """Whether `password` is the one `stored` hashes. One the hasher refuses to check (bcrypt past
    72 bytes raises ValueError) is not: every stored hash came from a password it accepted. The
    refusal is logged, because a hasher that cannot load (a passlib backend that does not match
    its bcrypt) refuses every password, and that must not read as users mistyping."""
    try:
        ok: bool = verify_password(password, stored)
    except ValueError as exc:
        refused = type(exc).__qualname__
        logger.warning("password_check_refused", extra={"error": refused})
        return False
    return ok


def _issue_token(path: Path) -> tuple[str, str]:
    """(the current setup token, ""), creating it if no worker has yet, or ("", why there is none).

    Written to a private temporary file and then hard-linked into place, so a second worker either
    links first or reads a complete token: never an empty file mid-write."""
    staged = path.with_name(f"{path.name}.{secrets.token_hex(8)}")
    try:
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        return "", (
            f"the token file cannot be created in {path.parent} ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file in a writable directory"
        )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(32))
        os.link(staged, path)
    except FileExistsError:
        # Another worker's token, or a file this process did not write (one another local user
        # planted in a shared temp directory would be a token they know): never replaced, so no
        # two workers can each log a token of their own.
        pass
    except OSError as exc:
        return "", (
            f"the token file cannot be written into place ({exc.strerror}): set "
            "SETUP_TOKEN_FILE to a file on a writable filesystem with hard links"
        )
    finally:
        staged.unlink(missing_ok=True)
    # Read back through the same check `/setup` applies, so the log never shows a token it refuses.
    return _token_at(path)


_NOT_OWN = (
    "the token file is not this process's own private file (a regular file it owns that no "
    "other user can read): remove it and restart"
)


def _token_at(path: Path) -> tuple[str, str]:
    """(the token in `path`, "") or ("", why it holds none). Trusted only as a regular file (not a
    link, a pipe or a directory) this process's user owns that no other user can read or write.
    Opened without blocking, so a pipe planted at the path cannot hang the caller."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        why = f"the token file cannot be opened ({exc.strerror})"
        return "", f"{why}: remove it and restart"
    try:
        st = os.fstat(fd)
        # POSIX: a platform without owners checks the type only
        euid = getattr(os, "geteuid", None)
        if not (
            stat.S_ISREG(st.st_mode)
            and (euid is None or (st.st_uid == euid() and not st.st_mode & 0o077))
        ):
            return "", _NOT_OWN
        data = os.read(fd, 4096)
    except OSError as exc:
        why = f"the token file cannot be read ({exc.strerror})"
        return "", f"{why}: remove it and restart"
    finally:
        os.close(fd)
    try:
        token = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        token = ""
    if not token:
        return "", "the token file holds no token: remove it and restart"
    return token, ""


def _read_token(path: Path) -> str:
    """The token `/setup` accepts: the one in `path` when it is trusted (`_token_at`), else ""."""
    return _token_at(path)[0]


def _discard_token(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # a file another user owns in a sticky temp directory
        logger.warning(
            "admin_setup_token_not_discarded",
            extra={"path": str(path), "error": exc.strerror},
        )


def _discard_setup_token(_session: object) -> None:
    _discard_token(SETUP_TOKEN_FILE)


class AdminBootstrapCoreService:
    """First boot, `/setup`, recovery and the forced change. Transport-agnostic: the view, the CLI
    and the startup hook all call these methods; none of them opens a transaction here."""

    # the device cookie's name and lifetime, as the web seam sets it
    device_cookie_name = DEVICE_COOKIE_NAME
    device_cookie_max_age = DEVICE_COOKIE_MAX_AGE_SECONDS

    async def bootstrap(self, db: AsyncSession) -> BootstrapResult:
        """Startup's one call. Seeds the first admin from the environment only while the user table
        is empty, and otherwise says why not. Never raises for a bad seed."""
        await admin_bootstrap_crud.lock_first_boot(db)
        if await admin_bootstrap_crud.count_users(db) > 0:
            await asyncio.to_thread(_discard_token, SETUP_TOKEN_FILE)
            return self._logged(
                BootstrapResult(
                    BootstrapOutcome.USERS_EXIST,
                    "users exist: the INITIAL_ADMIN_* seed is ignored and /setup is closed",
                )
            )
        login, login_problem = _env_value(SEED_LOGIN)
        password, password_problem = _env_value(SEED_PASSWORD)
        problem = login_problem or password_problem
        if not (login or password or problem):
            return await self._open_setup(
                BootstrapOutcome.SETUP, "no INITIAL_ADMIN_* seed is configured"
            )
        if not problem and not (login and password):
            problem = f"set both {SEED_LOGIN} and {SEED_PASSWORD}"
        problem = (
            problem
            or login_policy_problem(login)
            or await _password_problem(db, password)
        )
        password_hash = ""
        if not problem:
            try:
                password_hash = await _hash(password)
            except PasswordPolicyError as exc:
                problem = str(exc)
        if problem:
            return await self._open_setup(BootstrapOutcome.SEED_REJECTED, problem)
        await admin_bootstrap_crud.add_admin(
            db, login, password_hash, must_change_password=True
        )
        return self._logged(
            BootstrapResult(
                BootstrapOutcome.SEEDED,
                f"seeded the first admin {login} from INITIAL_ADMIN_*; "
                "they must change the password at first sign-in",
            )
        )

    async def setup_open(self, db: AsyncSession) -> bool:
        """`/setup` exists only while there are zero users. Once users exist the one-time token is
        discarded here, so a token from an earlier empty state cannot claim the install again if its
        users are later removed (`/setup` itself leaves it until its transaction has landed)."""
        users: int = await admin_bootstrap_crud.count_users(db)
        if users:
            await asyncio.to_thread(_discard_token, SETUP_TOKEN_FILE)
        return users == 0

    async def create_first_admin(
        self, db: AsyncSession, token: str, login: str, password: str
    ) -> None:
        """Create the first admin through `/setup`. Re-checks under the first-boot lock, in the
        caller's transaction, that there is still no user, then checks the one-time token."""
        await admin_bootstrap_crud.lock_first_boot(db)
        if await admin_bootstrap_crud.count_users(db) > 0:
            await asyncio.to_thread(_discard_token, SETUP_TOKEN_FILE)
            raise SetupClosedError
        expected = await asyncio.to_thread(_read_token, SETUP_TOKEN_FILE)
        submitted = token.strip()
        if (
            not expected
            or not _encodable(submitted)
            or not hmac.compare_digest(submitted.encode(), expected.encode())
        ):
            # no submitted field: the token was refused, so the login names no one, and a setup
            # form's login field can hold a password typed into the wrong box
            logger.warning("admin_setup_token_refused")
            raise SetupTokenError
        problem = login_policy_problem(login) or await _password_problem(db, password)
        if problem:
            raise PasswordPolicyError(problem)
        # The admin chose this password, so no forced change follows.
        await admin_bootstrap_crud.add_admin(
            db, login, await _hash(password), must_change_password=False
        )
        # The token goes only once the admin row has landed: a failed transaction leaves it working
        # (v2 deleted it first, so a retry got 403 until a restart), a landed one leaves no token from
        # this empty state to claim the install with should its users later be removed.
        event.listen(db.sync_session, "after_commit", _discard_setup_token, once=True)
        logger.info("admin_setup_completed", extra={"login": login})

    async def reset_password(self, db: AsyncSession, login: str) -> str:
        """Give `login` a random temporary password, returned once, that must be changed at the next
        sign-in. The recovery CLI calls this; so may an admin's reset-another-user route, with a
        login someone typed: one the driver cannot bind (a lone surrogate, NUL on PostgreSQL) is
        nobody, never a query that fails inside the driver. The user's row is locked from its read to
        the end of the caller's transaction, so a change running meanwhile cannot overwrite it."""
        user = (
            await admin_bootstrap_crud.get_by_login_for_update(db, login)
            if _bindable(db, login)
            else None
        )
        if user is None:
            raise UnknownUserError(login)
        # the recovery channel's proof: the sign-in throttle checks this shape through the untrusted
        # lockout while the change is due, so a flood cannot keep the owner from recovering
        temporary = RECOVERY_PASSWORD_PREFIX + secrets.token_urlsafe(15)
        await admin_bootstrap_crud.set_password(
            db,
            user,
            await _hash(temporary),
            must_change_password=True,
            devices_revoked_at=datetime.now(UTC),
        )
        logger.warning("password_reset_to_temporary", extra={"login": login})
        return temporary

    async def change_password(
        self, db: AsyncSession, login: str, current_password: str, new_password: str
    ) -> object:
        """A user's own change: the current password is required, checked under the lockout
        (`current_password_attempt`: a stolen session cannot guess it), the new one must differ
        from it, and the forced change clears. Every session ends (the caller signs the user in again).
        A new password the policy or the hasher refuses is refused before the lockout counts and
        before the current one is looked at, and nothing refuses after it: a stolen session cannot test
        a guess without changing the password. A new password that only hashes the same as the current
        one (a bcrypt that truncates at 72 bytes) is taken, a forced change included: refusing it would
        answer the guess. The count clears only once the write has worked.

        No change route is emitted, so the caller's handler owes: the login from the session, never
        the form; `CurrentPasswordLockedError` caught before its parent `CurrentPasswordError`, whose
        own text is empty, so the handler supplies the words; `PasswordPolicyError`, whose text is safe
        to show; signing the user in again, and trusting this browser again with
        `AdminBootstrapViewService().set_device_cookie(response, user)` on the user this returns
        (the change revoked every device cookie of the account, this browser's too); and a refusal
        that does not undo a durable count (the
        lockout's EDIT THIS). `password_policy_problem` runs before the lockout, so a policy comparing
        against this user's own history would answer guesses unthrottled: never compare it there.

        The lockout counts first, on an unlocked read of the row. Then the row is read again, locked
        to the end of the caller's transaction, and the current password is compared with that
        committed hash: a recovery reset or another change that landed meanwhile is seen, one that
        comes later waits, and nothing this change writes overwrites a set it never saw. A login
        the driver cannot bind (a lone surrogate, NUL on PostgreSQL), which no row holds, is nobody;
        every other login, NUL included where the database stores it, is looked up."""
        user = (
            await admin_bootstrap_crud.get_by_login_unlocked_not_for_sign_in(db, login)
            if _bindable(db, login)
            else None
        )
        if user is None:
            raise UnknownUserError(login)
        problem = await _password_problem(db, new_password)
        if not problem and new_password == current_password:
            problem = "the new password is the current one"
        if problem:
            raise PasswordPolicyError(problem)
        new_hash = await _hash(new_password)
        stored = admin_bootstrap_crud.password_hash_of(user)
        # counted before the comparison, so a locked login is refused without one, and before the
        # row lock, so a count committed in a transaction of its own is not waiting on this one
        locked = await current_password_attempt(db, login, stored)
        if locked:
            logger.warning("password_change_locked", extra={"login": login})
            raise CurrentPasswordLockedError(locked)
        # the row again, locked: the current password is compared with the hash that is committed
        # now, and no set can land between that comparison and this change's write
        user = await admin_bootstrap_crud.get_by_login_for_update(db, login)
        if user is None:
            raise UnknownUserError(login)
        committed = admin_bootstrap_crud.password_hash_of(user)
        if not _encodable(current_password) or not await _verified(
            current_password, committed
        ):
            raise CurrentPasswordError
        await admin_bootstrap_crud.set_password(
            db,
            user,
            new_hash,
            must_change_password=False,
            devices_revoked_at=datetime.now(UTC),
        )
        await current_password_verified(db, login, stored)
        return user

    def device_cookie(self, user: object) -> str | None:
        """A new device cookie for `user`, whom `sign_in` just returned: the login sets it as
        DEVICE_COOKIE_NAME (max_age DEVICE_COOKIE_MAX_AGE_SECONDS, Secure, HttpOnly, SameSite=Lax,
        path /; the web seam's `set_device_cookie`), so this browser is a trusted client of the
        account at its next sign-in. None when device cookies are off (`device_cookie_secret`) or
        `user` is no user row. Its value is "<account>.<nonce>.<issued>.<signature>": the account as
        a digest of its id, a random nonce, the issue time in milliseconds and an HMAC-SHA256 over
        them (OWASP: "LOGIN,NONCE,SIGNATURE")."""
        key = _device_key()
        if key is None or not isinstance(user, admin_bootstrap_crud.UserRow):
            return None
        who = hashlib.sha256(
            str(admin_bootstrap_crud.identity_of(user)).encode()
        ).hexdigest()[:32]
        issued = int(time.time() * 1000)
        after = _cut_off_seconds(admin_bootstrap_crud.devices_valid_after(user))
        if after is not None:
            # strictly after the account's last password set, in the cookie's milliseconds, as a
            # session is stamped after its cut-off: a cookie minted in the same millisecond as the set
            # (the change that just signed this browser in again) is not revoked by it
            issued = max(issued, math.floor(after * 1000) + 1)
        payload = f"{who}.{secrets.token_urlsafe(24)}.{issued}"
        return f"{payload}.{_device_signature(key, payload)}"

    async def sign_in(
        self,
        db: AsyncSession,
        login: str,
        password: str,
        *,
        client: str | None = None,
        device: str | None | _NoDevice = _NO_DEVICE,
    ) -> admin_bootstrap_crud.UserRow | None:
        """THE sign-in (FLEET-ADMIN-BOOTSTRAP-STANDARD): the user whose `login` and `password` match,
        or None. The login handler calls it before any other database work of the request and
        issues the session only on the user it returns, in the same request transaction, then sends
        that user to the view's `login_destination`. On None it answers one generic failure ("wrong
        login or password"), whatever the cause. It never raises for a refusal and never locks an
        account.

        The password is checked on an unlocked read: an unknown login or a wrong password takes no
        lock, so neither queues on a row nor holds the database's write lock. Only on a match is the
        row read again through `get_by_login_for_update`, locked to the end of the caller's
        transaction, and the user is returned only if its stored hash is still the one that matched
        and the crud's `may_sign_in` still passes (the user model's `is_active`). Every password set
        takes the same lock, so a recovery reset or a change that landed after the check changes the
        hash and the sign-in is refused, and one that arrives later waits for this transaction and
        its cut-off ends the session the caller issues here.

        Each attempt first reserves a slot in the sign-in throttle (its EDIT THIS) and waits for
        it, or is refused unchecked (None) when its schedule is full past the throttle's horizon.
        The schedule is the account's for `client`, the address the request came from as the app's
        trusted-proxy setup gives it (`request.client.host`): one address's guesses never fill
        another address's schedule. `device` is the request's DEVICE_COOKIE_NAME cookie (None when
        it sent none): passing it runs the device-cookie protocol, in which every client without a
        valid cookie for the account shares one count and lockout, and a browser the account signed
        in from is never refused by it. Without `client`, every sender shares the account's one schedule; while it waits it holds no connection when it began the request's transaction itself
        (it ends that transaction, which holds only its own read). An unknown login is checked
        against a decoy hash made at import, by the current hasher, so it costs what a wrong
        password costs; the answer's timing is uniform once every stored hash is at the current
        scheme and cost (`password_needs_rehash` replaces an older one on each successful sign-in;
        `--playbook admin-bootstrap` names the step for accounts that never sign in)."""
        began = not db.in_transaction()
        typed = _encodable(password)
        bindable = _bindable(db, login) and len(login) <= _MAX_LOGIN
        user = (
            await admin_bootstrap_crud.get_by_login_unlocked_not_for_sign_in(db, login)
            if bindable
            else None
        )
        if user is None:
            stored = _DECOY_HASH
            key = (
                f"login:{admin_bootstrap_crud.login_key(login)}"
                if bindable
                else "login:<unreadable>"
            )
            user_id: object = None
        else:
            stored = admin_bootstrap_crud.password_hash_of(user)
            user_id = admin_bootstrap_crud.identity_of(user)
            # the hash's digest, not its text: hashes of one scheme share a long prefix
            key = f"user:{user_id}:" + (
                hashlib.sha256(stored.encode()).hexdigest()[:16]
                if isinstance(stored, str) and stored
                else "none"
            )
        bucket = None if client is None else _client_bucket(client)
        if bucket is not None:
            key = f"{key}|{bucket}"
        # the device-cookie protocol's count: one per trusted cookie, one for every untrusted client
        # of the account (by its id, so a new hash keeps it); none for a login that does not exist
        counted: str | None = None
        trusted = False
        if not isinstance(device, _NoDevice) and user is not None:
            nonce = _device_nonce(
                device, user_id, admin_bootstrap_crud.devices_valid_after(user)
            )
            trusted = nonce is not None
            counted = f"device:{nonce}" if trusted else f"account:{user_id}"
        held = False  # this attempt is held against `counted`'s count while it runs
        if counted is not None:
            held = await sign_in_count_reserve(db, counted)
        recovering = (
            counted is not None
            and not held
            and not trusted
            and user is not None
            and admin_bootstrap_crud.password_change_required(user)
            and typed
            and _RECOVERY_SHAPE.fullmatch(password) is not None
        )
        if counted is not None and not held and not recovering:
            # untrusted clients share one lockout, a trusted cookie has its own: refused unchecked,
            # booking no per-address slot
            wait = SIGN_IN_MAX_DELAY_SECONDS + 1.0
        elif trusted:
            wait = 0.0  # a trusted cookie is exempt from the per-address schedules
        else:
            wait = await sign_in_reserve(db, key)
            if wait > SIGN_IN_MAX_DELAY_SECONDS and held and counted is not None:
                await sign_in_count_released(db, counted)  # refused before its check
                held = False
        if wait > SIGN_IN_MAX_DELAY_SECONDS:
            # the key's schedule is full past the horizon: refused unchecked, as a wrong password
            logger.warning(
                "sign_in_refused_throttled", extra={"delay_seconds": round(wait, 3)}
            )
            return None
        if wait > 0:
            logger.warning("sign_in_throttled", extra={"delay_seconds": round(wait, 3)})
            if began and db.in_transaction():
                # this transaction holds only the read above: free its connection
                await db.rollback()
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                await sign_in_released(db, key)  # the client went away
                if held and counted is not None:
                    await sign_in_count_failed(
                        db, counted
                    )  # it was a guess the count holds
                raise
        real = isinstance(stored, str) and bool(stored)
        try:
            matched = await _verified(
                password if typed else "", stored if real else _DECOY_HASH
            )
        except BaseException:
            if held and counted is not None:
                await sign_in_count_failed(db, counted)
            raise
        if user is None or not typed or not real or not matched:
            if held and counted is not None:
                await sign_in_count_failed(
                    db, counted
                )  # OWASP: register the failed attempt
            return None
        # the right password clears its key BEFORE the lock: no EDIT THIS code (a shared store's
        # clear) runs between the locked re-read and the caller's issue, where a commit would end it
        await sign_in_cleared(db, key)
        if counted is not None:
            if held:
                await sign_in_count_released(db, counted)
            await sign_in_count_cleared(db, f"account:{user_id}")
            if counted != f"account:{user_id}":
                await sign_in_count_cleared(db, counted)
        locked = await admin_bootstrap_crud.get_by_login_for_update(db, login)
        if (
            locked is None
            or admin_bootstrap_crud.identity_of(locked) != user_id
            or admin_bootstrap_crud.password_hash_of(locked) != stored
            or not admin_bootstrap_crud.may_sign_in(locked)
        ):
            return None
        if password_needs_rehash(stored):
            await admin_bootstrap_crud.rehash(db, locked, await _hash(password))
        return locked

    async def needs_password_change(self, db: AsyncSession, login: str) -> bool:
        """True while `login` is still on a seeded or reset password. A login the driver cannot
        bind (a lone surrogate, NUL on PostgreSQL) cannot be looked up, so the answer fails
        closed: the change form, not every page."""
        if not _bindable(db, login):
            return True
        user = await admin_bootstrap_crud.get_by_login_unlocked_not_for_sign_in(
            db, login
        )
        return user is not None and admin_bootstrap_crud.password_change_required(user)

    async def _open_setup(
        self, outcome: BootstrapOutcome, detail: str
    ) -> BootstrapResult:
        token, problem = await asyncio.to_thread(_issue_token, SETUP_TOKEN_FILE)
        if not token:
            logger.warning(
                "admin_setup_token_unavailable",
                extra={
                    "path": str(SETUP_TOKEN_FILE),
                    "detail": f"every /setup token is refused: {problem}",
                },
            )
            return self._logged(BootstrapResult(outcome, detail))
        return self._logged(BootstrapResult(outcome, detail, token))

    @staticmethod
    def _logged(result: BootstrapResult) -> BootstrapResult:
        """Startup logs which path ran. The token is logged ON PURPOSE: reading the server log is
        the proof of ownership that claims an exposed, empty instance."""
        if result.setup_token is None:
            logger.info(
                "admin_bootstrap",
                extra={"outcome": result.outcome.value, "detail": result.detail},
            )
        else:
            logger.warning(
                "admin_bootstrap",
                extra={
                    "outcome": result.outcome.value,
                    "detail": result.detail,
                    "setup": f"open /setup and enter the token {result.setup_token}",
                },
            )
        return result
