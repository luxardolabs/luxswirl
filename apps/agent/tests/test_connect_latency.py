"""A TCP check's latency is its connection's, whatever else the agent is doing.

With many checks started at once, the event loop comes round to a finished
connect tens of milliseconds after the kernel finished it, and a lookup waits
for a thread and for the loop again. Neither is the target's latency.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from app.checks import _ssrf_policy
from app.checks import dns as dns_mod
from app.checks import tcp as tcp_mod
from app.checks._connect_time import handshake_ms
from app.checks.dns import DNSCheck
from app.checks.tcp import TCPCheck

pytestmark = pytest.mark.unit


def _cfg(check_type: str, target: str, **fields: Any) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": check_type,
        "check_type": check_type,
        "target": target,
        "timeout": 10,
        **fields,
    }


@pytest.fixture
def port() -> Iterator[int]:
    """A listener whose connections the kernel completes at once."""
    with socket.create_server(("127.0.0.1", 0), backlog=200) as listener:
        yield listener.getsockname()[1]


async def test_a_busy_agent_reports_the_connections_own_time(port: int) -> None:
    async def busy() -> None:
        for _ in range(20):
            until = time.perf_counter() + 0.02
            while time.perf_counter() < until:
                pass  # the other checks' work on the loop
            await asyncio.sleep(0)

    checks = [TCPCheck(_cfg("tcp", "127.0.0.1", port=port)) for _ in range(60)]
    *results, _ = await asyncio.gather(*(c.run() for c in checks), busy())

    assert all(r["success"] for r in results), results[0]
    slowest = max(r["latency_ms"] for r in results)
    assert slowest < 10, f"slowest {slowest} ms for a loopback connect"
    assert all(r["connect_latency_ms"] == r["latency_ms"] for r in results)


async def test_a_slow_name_lookup_is_reported_apart(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    real = socket.getaddrinfo

    def slow(host: str, *args: Any, **kwargs: Any) -> Any:
        if host == "slow.test":
            time.sleep(0.2)
            host = "127.0.0.1"
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    result = await TCPCheck(_cfg("tcp", "slow.test", port=port)).run()

    assert result["success"] is True, result
    assert result["latency_ms"] < 100
    assert result["metrics"]["tcp"]["lookup_ms"] >= 200


async def test_an_address_waits_for_no_lookup_thread(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    async def no_pool(*_: Any, **__: Any) -> Any:
        raise AssertionError("an address was sent to the lookup pool")

    monkeypatch.setattr(tcp_mod, "run_blocking", no_pool)
    monkeypatch.setattr(_ssrf_policy, "run_blocking", no_pool)

    result = await TCPCheck(_cfg("tcp", "127.0.0.1", port=port)).run()
    assert result["success"] is True, result
    assert "metrics" not in result
    # What the http, json and ping checks connect by.
    assert await _ssrf_policy.lookup_allowed_addresses("127.0.0.1") == ["127.0.0.1"]


async def test_an_address_is_still_held_to_the_policy() -> None:
    with pytest.raises(_ssrf_policy.SsrfBlockedError):
        await _ssrf_policy.lookup_allowed_addresses("169.254.169.254")


async def test_a_dns_checks_latency_starts_at_its_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Resolver:
        def __init__(self) -> None:
            time.sleep(0.2)  # reading the host's resolver configuration

        async def resolve(self, *_: Any) -> Any:
            raise dns_mod.dns.resolver.NoAnswer

    timed: list[float] = []
    monkeypatch.setattr(dns_mod.dns.asyncresolver, "Resolver", _Resolver)
    monkeypatch.setattr(
        DNSCheck, "start_timer", lambda self: timed.append(time.perf_counter())
    )
    begun = time.perf_counter()
    await DNSCheck(
        _cfg("dns", "example.test", record_type="A", nameserver="127.0.0.1")
    ).run()

    assert timed[0] - begun >= 0.2


class _Writer:
    """A connection whose kernel answers `info`."""

    def __init__(self, info: bytes | OSError) -> None:
        self.info = info

    def get_extra_info(self, _: str) -> _Writer:
        return self

    def getsockopt(self, *_: int) -> bytes:
        if isinstance(self.info, OSError):
            raise self.info
        return self.info


def _tcp_info(rtt_us: int, resent: int) -> bytes:
    info = bytearray(104)
    struct.pack_into("=I", info, 68, rtt_us)
    struct.pack_into("=I", info, 100, resent)
    return bytes(info)


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (_tcp_info(1250, 0), 1.25),
        (_tcp_info(1250, 1), None),  # the SYN was sent again
        (_tcp_info(0, 0), None),
        (b"\x00" * 8, None),
        (OSError("not supported"), None),
    ],
    ids=["measured", "resent", "no figure", "short", "refused"],
)
def test_the_kernels_figure_is_used_only_when_it_is_the_whole_wait(
    info: bytes | OSError, expected: float | None
) -> None:
    assert handshake_ms(_Writer(info)) == expected
