"""Request-level helpers for client identification.

Provides trusted-proxy-aware client IP extraction used by:
- Rate limiter key function (per-client buckets behind a reverse proxy)
- Audit logging (auth failures, agent registrations, etc.)

The trust model: X-Forwarded-For is only honored when the direct TCP peer
is a trusted proxy: within `settings.security.trusted_proxy_networks`, or one
of the addresses a name in `settings.security.trusted_proxy_hosts` resolves to.
This prevents a client that can reach the FastAPI process directly, from the
internet or from a private network beside it, from choosing its own
rate-limit bucket via the X-Forwarded-For header.

The names are resolved off the request path, by `refresh_trusted_proxy_hosts`,
which the server runs at startup and every PROXY_HOSTS_REFRESH_SECONDS after
(`app/background/trusted_proxy_refresh.py`), so a request never waits on DNS.
Until a name resolves, its proxy is not trusted: its clients share the proxy's
bucket, which is safe, not open.
"""

from __future__ import annotations

import asyncio
import re
from functools import lru_cache
from ipaddress import IPv6Address, ip_address, ip_network
from typing import TYPE_CHECKING

from app.core.config import settings
from app.shared.logger import get_logger

if TYPE_CHECKING:
    from ipaddress import IPv4Network, IPv6Network

    from fastapi import Request

logger = get_logger("luxswirl.core.request_helpers")

# How often the proxy names are looked up again: a restarted proxy container
# can come back on another address.
PROXY_HOSTS_REFRESH_SECONDS = 30.0

_proxy_host_ips: frozenset[str] = frozenset()

# A forwarded hop that carries a port, as some proxies append it: `ip:port`, and
# `[v6]` or `[v6]:port`.
_V4_WITH_PORT = re.compile(r"([0-9.]+):[0-9]{1,5}")
_V6_IN_BRACKETS = re.compile(r"\[([^\[\]]*:[^\[\]]*)\](?::[0-9]{1,5})?")


@lru_cache(maxsize=1)
def _trusted_networks_cache_key() -> tuple[str, ...]:
    """Cache key based on the current configured CIDRs (so updates invalidate)."""
    return tuple(settings.security.trusted_proxy_networks)


@lru_cache(maxsize=1)
def _parsed_trusted_networks() -> list[IPv4Network | IPv6Network]:
    """Parsed CIDR list, cached. Invalidates when the config tuple changes."""
    nets: list[IPv4Network | IPv6Network] = []
    for cidr in _trusted_networks_cache_key():
        try:
            nets.append(ip_network(cidr, strict=False))
        except ValueError as exc:
            # A misconfigured CIDR is skipped rather than crashing startup, and
            # said once (the parse is cached): an operator's typo is otherwise
            # a proxy whose forwarded address is never honored, with no trace.
            logger.warning(
                "Trusted proxy network skipped: not a network",
                extra={"network": cidr, "error": exc},
            )
            continue
    return nets


def reset_trusted_networks_cache() -> None:
    """Clear the trusted-proxy caches so a config change takes effect.

    Public entry point for cache invalidation — used by tests (which mutate
    the configured CIDRs and hosts between cases) and available to runtime code
    that reconfigures the trusted proxies without a restart.
    """
    global _proxy_host_ips
    _trusted_networks_cache_key.cache_clear()
    _parsed_trusted_networks.cache_clear()
    _proxy_host_ips = frozenset()


async def _resolve_host(host: str) -> set[str]:
    """Every address `host` resolves to, without blocking the event loop."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    return {str(info[4][0]) for info in infos}


async def refresh_trusted_proxy_hosts() -> None:
    """Resolve `trusted_proxy_hosts` and trust exactly the addresses found.

    A name that does not resolve (no such proxy in this deployment, or no
    valid host name at all) adds nothing; the others still count.
    """
    global _proxy_host_ips
    found: set[str] = set()
    for host in settings.security.trusted_proxy_hosts:
        try:
            found |= await _resolve_host(host)
        # swallowed-exceptions: a name that does not resolve is an expected
        # absence (the default `nginx` outside compose), looked up every 30 s,
        # so a warning would repeat forever; it adds nothing and the rest count.
        # A name the resolver cannot even encode (a label over 63 characters
        # raises UnicodeError from the idna codec, a NUL ValueError) is as
        # unresolvable as one it looks up and misses: it must not stop the rest.
        except (OSError, ValueError) as exc:
            logger.debug(
                "Trusted proxy host did not resolve",
                extra={"host": host, "error": type(exc).__name__},
            )
    _proxy_host_ips = frozenset(found)


def _is_trusted_proxy(ip_str: str) -> bool:
    try:
        ip = ip_address(ip_str)
    except ValueError:
        return False
    if str(ip) in _proxy_host_ips:
        return True
    return any(ip in n for n in _parsed_trusted_networks())


def _forwarded_values(request: Request, name: str) -> list[str]:
    """Every value of a list header, in order: a proxy may add a line of its own
    after the client's, and the lines are then one list (RFC 9110 section 5.3)."""
    return [
        value.strip()
        for line in request.headers.getlist(name)
        for value in line.split(",")
    ]


def _hop_address(hop: str) -> str | None:
    """The address a forwarded hop names, its port and zone dropped, or None when
    it names none (`unknown`, an obfuscated name, an empty value)."""
    match = _V4_WITH_PORT.fullmatch(hop) or _V6_IN_BRACKETS.fullmatch(hop)
    address = match.group(1) if match else hop
    try:
        return str(ip_address(address.partition("%")[0]))
    except ValueError:
        return None


def client_address(request: Request) -> str | None:
    """The client's IP address in canonical form, or None when it has none (a
    unix socket, a test client). An IPv4 one a dual-stack proxy wrote as IPv6
    (`::ffff:203.0.113.9`) is the IPv4 one."""
    named = _hop_address(client_ip_from_request(request))
    if named is None:
        return None
    address = ip_address(named)
    mapped = address.ipv4_mapped if isinstance(address, IPv6Address) else None
    return str(mapped or address)


def client_ip_from_request(request: Request) -> str:
    """Return the real client IP, honoring X-Forwarded-For only from trusted proxies.

    Logic:
    1. Read direct TCP peer (request.client.host).
    2. If the peer is NOT a trusted proxy, return it directly — any
       X-Forwarded-For header is ignored (could be attacker-supplied).
    3. If the peer IS trusted, walk the X-Forwarded-For chain, every line of it,
       right-to-left (closest proxy first) and return the first hop that is NOT
       a trusted proxy — that's the original client.
    4. A hop that names no address ends the walk at the last address known good:
       what stands left of it was written further out, by the client at worst.
    5. If the entire chain is trusted (or empty), fall back to the direct peer.
    """
    direct = request.client.host if request.client else "unknown"
    if direct == "unknown":
        return direct

    if not _is_trusted_proxy(direct):
        # Not behind a trusted proxy — ignore XFF entirely.
        return direct

    known_good = direct
    # Walk right-to-left: the rightmost hop was added by the closest proxy.
    for hop in reversed(_forwarded_values(request, "x-forwarded-for")):
        address = _hop_address(hop)
        if address is None:
            return known_good
        if not _is_trusted_proxy(address):
            return address
        known_good = address

    # Whole chain is trusted (e.g., internal traffic) — return direct peer.
    return direct


def site_url_from_request(request: Request) -> str:
    """`scheme://host[:port]` as the client reached this server.

    The scheme is the one a trusted proxy names in X-Forwarded-Proto (it ends TLS,
    so the app itself sees http), the last value when there are several, since
    any before it may be the client's; else the request's own. The host is the Host
    header's, which the trusted-host middleware has already judged.
    """
    scheme = request.url.scheme
    direct = request.client.host if request.client else ""
    if _is_trusted_proxy(direct):
        forwarded = _forwarded_values(request, "x-forwarded-proto")
        if forwarded and forwarded[-1].lower() in ("http", "https"):
            scheme = forwarded[-1].lower()
    return f"{scheme}://{request.url.netloc}"
