"""An HTTP or JSON check on a host that does not resolve is named so.

Those checks resolve their host through the SSRF-vetted transport, which raises
`NoAddressError` (the cause of httpx's `ConnectError`) when the host has no
address; the classifier names that failure by its type.
"""

from __future__ import annotations

import socket
from uuid import uuid4

import pytest
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.checks.tcp import TCPCheck
from app.shared.check_error import CheckFailureKind

pytestmark = pytest.mark.unit

HOST = "no-such-host.invalid"


def _cfg(check_type: str, target: str, **overrides) -> dict:
    return {
        "check_id": str(uuid4()),
        "name": f"{check_type}-r3",
        "check_type": check_type,
        "target": target,
        "retries": 1,
        "timeout": 2,
        **overrides,
    }


@pytest.fixture
def nxdomain(monkeypatch):
    """Every name lookup fails as an NXDOMAIN does."""

    def getaddrinfo(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


async def test_control_a_tcp_check_on_an_unresolvable_host_is_name_unresolved(
    nxdomain,
) -> None:
    result = await TCPCheck(_cfg("tcp", HOST, port=443)).run()

    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.NAME_UNRESOLVED.value


async def test_an_http_check_on_an_unresolvable_host_is_name_unresolved(
    nxdomain,
) -> None:
    result = await HTTPCheck(_cfg("http", f"http://{HOST}/health")).run()

    assert result["success"] is False
    assert "Could not resolve host" in result["error"]
    # A viewer reads "Connection failed" for a host that does not resolve.
    assert result["error_kind"] == CheckFailureKind.NAME_UNRESOLVED.value


async def test_a_json_check_on_an_unresolvable_host_is_name_unresolved(
    nxdomain,
) -> None:
    result = await JSONCheck(
        _cfg("json", f"http://{HOST}/status", json_path="status", expected_value="ok")
    ).run()

    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.NAME_UNRESOLVED.value
