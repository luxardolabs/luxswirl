"""Process-lifetime HTTP clients for the agent.

Building an `httpx.AsyncClient` per call pays DNS + TCP + TLS setup on every request
and defeats connection pooling entirely — at a few hundred checks a minute that is the
agent's single largest avoidable cost. Clients here are opened once and reused for the
process lifetime (collector.no_per_request_http).

Two surfaces:

- `server_client()` — talks to the LuxSwirl server (registration, artifact upload,
  config fetch). One client, default TLS verification.
- `check_client(verify=...)` — talks to arbitrary CHECK TARGETS, each connection
  on an address the SSRF policy allows (`checks._ssrf_http.VettedTransport`). `verify` is a
  transport-level setting, so it cannot be varied per request; clients are therefore
  pooled per distinct `verify` value (in practice two). Timeouts ARE per-request and
  must be passed at the call site, never baked into the client.

`aclose_all()` is called from the agent's shutdown path.
"""

from __future__ import annotations

from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from app.checks._request import RequestSettings
from app.checks._ssrf_http import VettedTransport
from app.checks._user_agent import CHECK_USER_AGENT
from app.core.tracing import traced
from app.shared.agent_protocol import (
    AGENT_KEY_REFUSED,
    AGENT_UNKNOWN,
    AGENT_UNKNOWN_STATUS,
    RECOVERY_SECRET_REFUSED,
    REFUSAL_HEADER,
    REFUSAL_STATUSES,
    REGISTRATION_KEY_REFUSED,
)

_server_client: httpx.AsyncClient | None = None
_check_clients: dict[tuple[bool, bool], httpx.AsyncClient] = {}


def server_client() -> httpx.AsyncClient:
    """Return the shared client for server-facing calls (created on first use)."""
    global _server_client
    if _server_client is None:
        _server_client = traced(httpx.AsyncClient(timeout=30.0))
    return _server_client


def _refusal_mark(response: httpx.Response) -> str | None:
    """The server's refusal mark on a 401 or 403, or None.

    The LuxSwirl server marks every refusal it sends an agent
    (`app.shared.agent_protocol`). A 401 or 403 without the mark is not the
    server's word on the agent's credentials, whatever its body looks like:
    a proxy, a gateway, a misrouted service or a server from before the mark
    sent it, and the agent retries it as a temporary failure.
    """
    if response.status_code not in REFUSAL_STATUSES:
        return None
    mark = response.headers.get(REFUSAL_HEADER)
    return mark if isinstance(mark, str) and mark else None


def is_marked_refusal(response: httpx.Response) -> bool:
    """Whether a 401 or 403 is the LuxSwirl server's own refusal."""
    return _refusal_mark(response) is not None


def refuses_agent_key(response: httpx.Response) -> bool:
    """Whether the server refused a heartbeat's key, sent without the
    recovery secret: the agent proves its secret next."""
    return _refusal_mark(response) == AGENT_KEY_REFUSED


def refuses_recovery_secret(response: httpx.Response) -> bool:
    """Whether the server refused the agent's recovery secret (a Revoke voids
    it). Only that refusal, to the heartbeat and to recover-key alike, makes
    the agent register again."""
    return _refusal_mark(response) == RECOVERY_SECRET_REFUSED


def refuses_registration_key(response: httpx.Response) -> bool:
    """Whether the server refused the shared registration key: the agent
    cannot recover a key or register until LUXSWIRL_AUTH_KEY is changed."""
    return _refusal_mark(response) == REGISTRATION_KEY_REFUSED


def names_agent_unknown(response: httpx.Response) -> bool:
    """Whether the server answered that it has no such agent (deleted, or its
    database reset): its 404 marked `agent-unknown`, the only 404 the agent
    registers again on. A 404 without the mark (a proxy's page, a wrong
    route, a server from before the mark) is temporary, credentials kept."""
    return (
        response.status_code == AGENT_UNKNOWN_STATUS
        and response.headers.get(REFUSAL_HEADER) == AGENT_UNKNOWN
    )


def server_refused(response: httpx.Response) -> bool:
    """Whether this answer is the server's own word against the agent: a 401
    or 403 it marked, or its 404 marked `agent-unknown`. Either holds the
    agent out (`Admission`); any other failure is temporary."""
    return is_marked_refusal(response) or names_agent_unknown(response)


def is_servers_error(response: httpx.Response) -> bool:
    """Whether the body is the LuxSwirl server's JSON error envelope, which a
    proxy's own error page is not."""
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and {"error", "request_id"} <= body.keys()


def check_client(*, verify: bool = True, reuse: bool = True) -> httpx.AsyncClient:
    """Return the shared client for check targets with this TLS-verification setting;
    without `reuse`, the one that opens a connection for each request and keeps none.

    Pass the per-check timeout on the REQUEST, not here — a client-level timeout would
    apply the first check's value to every other check sharing the connection pool.
    """
    client = _check_clients.get((verify, reuse))
    if client is None:
        # Every connection on an address the SSRF policy allows.
        # And with no cookie kept: every check shares this client, so a cookie
        # one target set would be sent to another's (`ssrf_guarded_send` keeps a
        # run's own cookies through its redirects).
        client = httpx.AsyncClient(
            transport=VettedTransport(verify=verify, reuse=reuse),
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            # A check's own `User-Agent` takes its place.
            headers={"User-Agent": CHECK_USER_AGENT},
        )
        _check_clients[verify, reuse] = client
    return client


def client_for(sending: RequestSettings) -> httpx.AsyncClient:
    """The client a check's request goes out on. A pooled connection is known by the
    target's name alone, so one dialled elsewhere (`connect_to`) would be taken for the
    target's by the next check of that name, its headers with it: that request, and one
    that carries a secret, gets a connection no other is handed."""
    alone = sending.connect_to is not None or bool(sending.names)
    return check_client(verify=sending.verify, reuse=not alone)


async def aclose_all() -> None:
    """Close every pooled client. Safe to call when nothing was ever opened."""
    global _server_client
    if _server_client is not None:
        await _server_client.aclose()
        _server_client = None
    for client in list(_check_clients.values()):
        await client.aclose()
    _check_clients.clear()
