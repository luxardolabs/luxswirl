"""Tests for core.request_helpers — trusted-proxy-aware client IP extraction."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.core.request_helpers import (
    client_ip_from_request,
    reset_trusted_networks_cache,
    site_url_from_request,
)
from starlette.datastructures import Headers
from starlette.requests import Request


def _make_request(direct_ip: str | None, *xff: str) -> SimpleNamespace:
    """A minimal Request stand-in, each of `xff` a header line of its own."""
    client = SimpleNamespace(host=direct_ip) if direct_ip is not None else None
    headers = Headers(raw=[(b"x-forwarded-for", line.encode()) for line in xff])
    return SimpleNamespace(client=client, headers=headers)


@pytest.fixture(autouse=True)
def _reset_helper_caches():
    """Clear lru_cache between tests so config changes take effect."""
    reset_trusted_networks_cache()
    yield
    reset_trusted_networks_cache()


@pytest.fixture
def default_trusted_networks():
    """An operator's config trusting RFC 1918 + loopback (the walk's own cases;
    the shipped default is in test_trusted_proxy_default.py)."""
    nets = ["127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    with patch("app.core.request_helpers.settings") as mock_settings:
        mock_settings.security.trusted_proxy_networks = nets
        mock_settings.security.trusted_proxy_hosts = []
        yield


def test_no_client_returns_unknown(default_trusted_networks):
    req = _make_request(direct_ip=None)
    assert client_ip_from_request(req) == "unknown"


def test_direct_untrusted_client_no_xff(default_trusted_networks):
    """Public IP, no proxy in front — return direct peer."""
    req = _make_request(direct_ip="93.184.216.34")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_direct_untrusted_client_ignores_spoofed_xff(default_trusted_networks):
    """Attacker hits FastAPI directly with a spoofed XFF — must be ignored."""
    req = _make_request("93.184.216.34", "1.1.1.1, 2.2.2.2")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_trusted_proxy_single_xff_hop(default_trusted_networks):
    """Behind one trusted proxy, real client is the only XFF entry."""
    req = _make_request("172.18.0.5", "93.184.216.34")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_trusted_proxy_chain_walks_to_first_untrusted(default_trusted_networks):
    """Chain of trusted proxies — first untrusted hop (right-to-left) wins."""
    # nginx (172.18.0.5) → traefik (10.0.0.5) → real client (93.184.216.34)
    req = _make_request("172.18.0.5", "93.184.216.34, 10.0.0.5")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_trusted_proxy_attacker_spoofs_first_hop(default_trusted_networks):
    """Even from a trusted proxy, the rightmost untrusted hop is the source.

    Attacker sends `X-Forwarded-For: 1.2.3.4` to the trusted proxy. The proxy
    appends the real client. We walk right-to-left and pick the rightmost
    untrusted hop — which is the proxy-appended real client, not the spoofed
    leftmost value.
    """
    # Spoofed-leftmost + real-client-rightmost (appended by trusted proxy)
    req = _make_request("172.18.0.5", "1.2.3.4, 93.184.216.34")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_trusted_proxy_empty_xff_returns_direct(default_trusted_networks):
    """Trusted proxy but no XFF header (internal request) — return proxy IP."""
    req = _make_request(direct_ip="172.18.0.5")
    assert client_ip_from_request(req) == "172.18.0.5"


def test_trusted_proxy_all_hops_trusted_returns_direct(default_trusted_networks):
    """All XFF hops are internal — return direct peer."""
    req = _make_request("172.18.0.5", "10.0.0.7, 192.168.1.4")
    assert client_ip_from_request(req) == "172.18.0.5"


def test_an_unreadable_hop_left_of_the_client_is_never_reached(
    default_trusted_networks,
):
    """Garbage a client sent, before the address its proxy appended."""
    req = _make_request("172.18.0.5", "not-an-ip, 93.184.216.34")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_xff_whitespace_handling(default_trusted_networks):
    """Leading/trailing whitespace around hops is tolerated."""
    req = _make_request("172.18.0.5", "  93.184.216.34  ,  10.0.0.5  ")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_loopback_treated_as_trusted(default_trusted_networks):
    """127.0.0.1 is in trusted defaults (test harness, dev)."""
    req = _make_request("127.0.0.1", "93.184.216.34")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_ipv6_trusted_proxy(default_trusted_networks):
    """IPv6 loopback peer trusts XFF — works without crashing."""
    req = _make_request("::1", "93.184.216.34")
    assert client_ip_from_request(req) == "93.184.216.34"


def test_empty_trusted_proxy_list_disables_xff_honoring():
    """If operator clears the trusted list, XFF is never honored."""
    with patch("app.core.request_helpers.settings") as mock_settings:
        mock_settings.security.trusted_proxy_networks = []
        reset_trusted_networks_cache()

        req = _make_request("127.0.0.1", "93.184.216.34")
        # Even loopback isn't trusted now — direct peer wins.
        assert client_ip_from_request(req) == "127.0.0.1"


def test_misconfigured_cidr_does_not_crash():
    """A typo'd CIDR is silently dropped, valid ones still apply."""
    with patch("app.core.request_helpers.settings") as mock_settings:
        mock_settings.security.trusted_proxy_networks = [
            "not-a-cidr",
            "127.0.0.0/8",
        ]
        reset_trusted_networks_cache()

        req = _make_request("127.0.0.1", "93.184.216.34")
        # Loopback still trusted via the valid CIDR, so XFF honored.
        assert client_ip_from_request(req) == "93.184.216.34"


# ── What a proxy writes that is not one bare address on one line ─────────────

CLIENT = "93.184.216.34"
FORGED = "203.0.113.7"
PROXY = "172.18.0.5"
INNER_PROXY = "10.0.0.5"


@pytest.mark.parametrize(
    "lines",
    [
        [f"{FORGED}, {CLIENT}"],
        # A proxy that adds a line of its own after the client's.
        [FORGED, CLIENT],
        [FORGED, FORGED, f"{CLIENT}, {INNER_PROXY}"],
        # A proxy that appends the peer with its port.
        [f"{FORGED}, {CLIENT}:41234"],
        [f"{FORGED}, {CLIENT}:41234, {INNER_PROXY}:443"],
    ],
)
def test_the_client_is_the_address_the_trusted_proxy_wrote(
    default_trusted_networks, lines: list[str]
) -> None:
    assert client_ip_from_request(_make_request(PROXY, *lines)) == CLIENT


@pytest.mark.parametrize(
    "hop", ["2001:DB8::7", "[2001:db8::7]", "[2001:db8::7]:41234", "2001:db8::7%eth0"]
)
def test_an_ipv6_hop_is_one_address_however_it_is_written(
    default_trusted_networks, hop: str
) -> None:
    request = _make_request(PROXY, f"{FORGED}, {hop}")
    assert client_ip_from_request(request) == "2001:db8::7"


@pytest.mark.parametrize(
    "hop",
    [
        "unknown",
        "_hidden",
        "",
        "93.184.216.34:",
        "93.184.216.34:port",
        "93.184.216.34:123456",
        "[93.184.216.34]:80",
        "[2001:db8::7",
    ],
)
def test_the_walk_stops_at_a_hop_it_cannot_read(
    default_trusted_networks, hop: str
) -> None:
    """What stands left of it was written further out, by the client at worst."""
    alone = _make_request(PROXY, f"{FORGED}, {hop}")
    behind = _make_request(PROXY, FORGED, f"{hop}, {INNER_PROXY}")
    assert client_ip_from_request(alone) == PROXY
    # The last address known good is the proxy that could be read.
    assert client_ip_from_request(behind) == INNER_PROXY


# ── The address a client reached the server at ──────────────────────────────


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        (PROXY, ["https"], "https://monitor.example.test"),
        # The value the trusted proxy wrote is the last one, on whichever line.
        (PROXY, ["http", "https"], "https://monitor.example.test"),
        (PROXY, ["https", "http"], "http://monitor.example.test"),
        (PROXY, ["http, https"], "https://monitor.example.test"),
        (PROXY, ["https, http"], "http://monitor.example.test"),
        # No header, or one that is no web scheme: the request's own.
        (PROXY, [], "http://monitor.example.test"),
        (PROXY, ["javascript"], "http://monitor.example.test"),
        (PROXY, ["https", "javascript"], "http://monitor.example.test"),
        # A client that is no trusted proxy does not choose the scheme.
        (CLIENT, ["https"], "http://monitor.example.test"),
    ],
)
def test_the_site_url_takes_its_scheme_from_a_trusted_proxy(
    default_trusted_networks, peer: str, forwarded: list[str], expected: str
) -> None:
    headers = [(b"host", b"monitor.example.test")]
    headers += [(b"x-forwarded-proto", value.encode()) for value in forwarded]
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp/",
            "query_string": b"",
            "headers": headers,
            "client": (peer, 1234),
            "server": ("server", 9000),
        }
    )

    assert site_url_from_request(request) == expected
