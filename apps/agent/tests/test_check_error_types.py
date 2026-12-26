"""Every failed check result carries its kind (`error_kind`) and its category
(`error_type`).

The server shows a reader who does not hold the check's credentials the kind
in place of the error's text, which quotes what the target said. The kind is
decided from the failure's type, never from that text.
"""

from __future__ import annotations

import socket
import ssl
from uuid import uuid4

import dns.resolver
import httpx
import pytest
from app.agent.check_executor import CheckExecutor
from app.checks import dns as dns_mod
from app.checks import http as http_mod
from app.checks import ping as ping_mod
from app.checks import tcp as tcp_mod
from app.checks._lookups import LookupTimeoutError
from app.checks._request_error import request_error_type
from app.checks.dns import DNSCheck
from app.checks.http import HTTPCheck
from app.checks.ping import PingCheck
from app.checks.tcp import TCPCheck
from app.shared.check_error import CheckFailureKind
from app.shared.ssrf import SsrfBlockedError
from test_http_assertions import matching

pytestmark = pytest.mark.unit

URL = "http://api.example.net/health"


def _cfg(check_type: str, target: str, **overrides) -> dict:
    return {
        "check_id": str(uuid4()),
        "name": f"{check_type}-kind",
        "check_type": check_type,
        "target": target,
        "retries": 1,
        **overrides,
    }


def _caused(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (None, CheckFailureKind.UNKNOWN_ERROR),
        (SsrfBlockedError("blocked"), CheckFailureKind.BLOCKED),
        (
            _caused(httpx.ConnectError("x"), ConnectionRefusedError(111, "refused")),
            CheckFailureKind.CONNECTION_REFUSED,
        ),
        (
            _caused(httpx.ConnectError("x"), socket.gaierror(-2, "unknown")),
            CheckFailureKind.NAME_UNRESOLVED,
        ),
        (LookupTimeoutError("slow"), CheckFailureKind.NAME_UNRESOLVED),
        (
            _caused(httpx.ConnectError("x"), ssl.SSLCertVerificationError("bad")),
            CheckFailureKind.TLS_ERROR,
        ),
        (httpx.ConnectTimeout("slow"), CheckFailureKind.TIMEOUT_ERROR),
        (httpx.ReadTimeout("slow"), CheckFailureKind.TIMEOUT_ERROR),
        (httpx.InvalidURL("bad"), CheckFailureKind.INVALID_CONFIG),
        (httpx.UnsupportedProtocol("ftp"), CheckFailureKind.INVALID_CONFIG),
        (UnicodeError("label"), CheckFailureKind.INVALID_CONFIG),
        (httpx.RemoteProtocolError("reset"), CheckFailureKind.CONNECTION_ERROR),
        (RuntimeError("other"), CheckFailureKind.UNKNOWN_ERROR),
    ],
)
def test_a_request_failure_is_named_by_its_type(error, kind) -> None:
    assert request_error_type(error) is kind


def _answering(status: int, text: str = "ok"):
    async def send(client, method, url, **kwargs):
        return httpx.Response(status, text=text, request=httpx.Request(method, url))

    return send


def _raising(error: BaseException):
    async def send(*args, **kwargs):
        raise error

    return send


async def test_a_wrong_status_is_an_http_status_failure(monkeypatch) -> None:
    monkeypatch.setattr(http_mod, "ssrf_guarded_send", _answering(403))

    result = await HTTPCheck(_cfg("http", URL)).run()

    assert result["success"] is False
    assert result["error_kind"] == "http_status"
    assert result["error_type"] == "unknown_error"
    assert result["http_status_code"] == 403


async def test_control_a_right_status_carries_no_kind(monkeypatch) -> None:
    monkeypatch.setattr(http_mod, "ssrf_guarded_send", _answering(200))

    result = await HTTPCheck(_cfg("http", URL)).run()

    assert result["success"] is True
    assert "error_type" not in result
    assert "error_kind" not in result


async def test_content_that_does_not_match_is_a_mismatch(monkeypatch) -> None:
    monkeypatch.setattr(http_mod, "ssrf_guarded_send", _answering(200, "down"))

    result = await HTTPCheck(_cfg("http", URL, assertions=matching("^up$"))).run()

    assert result["error_kind"] == "content_mismatch"


async def test_a_refused_request_is_connection_refused(monkeypatch) -> None:
    error = _caused(httpx.ConnectError("x"), ConnectionRefusedError(111, "no"))
    monkeypatch.setattr(http_mod, "ssrf_guarded_send", _raising(error))

    result = await HTTPCheck(_cfg("http", URL)).run()

    assert result["error_kind"] == "connection_refused"


async def test_a_refused_tcp_connect_is_connection_refused(monkeypatch) -> None:
    info = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 443))

    async def address_info(self, host, port):
        return info, None

    async def refuse(*args, **kwargs):
        raise ConnectionRefusedError(111, "refused")

    monkeypatch.setattr(TCPCheck, "_get_address_info", address_info)
    monkeypatch.setattr(tcp_mod, "assert_ip_allowed", lambda address: None)
    monkeypatch.setattr(tcp_mod.asyncio, "open_connection", refuse)

    result = await TCPCheck(_cfg("tcp", "db.example.net", port=443)).run()

    assert result["error_kind"] == "connection_refused"


async def _allowed(target: str) -> None:
    return None


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        (dns.resolver.NXDOMAIN(), "dns_nxdomain"),
        (dns.resolver.NoNameservers(), "dns_no_nameservers"),
    ],
)
async def test_a_dns_failure_is_named_by_its_type(monkeypatch, raised, kind) -> None:
    async def resolve(self, *args, **kwargs):
        raise raised

    monkeypatch.setattr(dns_mod, "target_allowed", _allowed)
    monkeypatch.setattr(dns_mod.dns.asyncresolver.Resolver, "resolve", resolve)

    result = await DNSCheck(
        _cfg("dns", "example.test", nameserver="192.0.2.53", record_type="A")
    ).run()

    assert result["error_kind"] == kind


async def test_a_ping_with_no_reply_is_host_unreachable(monkeypatch) -> None:
    async def addresses(host):
        return ["192.0.2.10"]

    async def no_reply(*args, **kwargs):
        return 1, b"", b"100% packet loss"

    monkeypatch.setattr(ping_mod, "lookup_allowed_addresses", addresses)
    monkeypatch.setattr(ping_mod, "run_subprocess_safely", no_reply)

    result = await PingCheck(_cfg("ping", "host.example.net")).run()

    assert result["error_kind"] == "host_unreachable"


def test_a_failure_the_executor_writes_carries_its_kind() -> None:
    check = HTTPCheck(_cfg("http", URL))

    result = CheckExecutor._failure(check, "timeout", CheckFailureKind.TIMEOUT_ERROR)

    assert result["error_kind"] == "timeout_error"


def test_a_success_never_carries_a_kind() -> None:
    check = HTTPCheck(_cfg("http", URL))

    result = check.create_result(
        success=True, latency_ms=1.0, error_type=CheckFailureKind.TIMEOUT_ERROR
    )

    assert "error_type" not in result
    assert "error_kind" not in result
