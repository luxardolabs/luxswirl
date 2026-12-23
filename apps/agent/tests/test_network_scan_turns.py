"""A dense subnet whose names do not resolve: every port that answers is tried, and
the scan ends in time."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.shared.jobs import network_scan
from app.shared.jobs.network_scan import SCAN_TIMEOUT_SECONDS, NetworkScanJob
from test_shared_network_scan import _JumpingLoop

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("subnet", "timeout", "live"),
    [("10.0.0.0/22", 10, 900), ("10.0.0.0/20", 10, 1000)],
    ids=["/22 with 900", "/20 with 1000"],
)
def test_ports_that_answer_at_once_are_tried_on_every_host(
    monkeypatch: pytest.MonkeyPatch, subnet: str, timeout: int, live: int
) -> None:
    asked = 0

    async def ping(*args: str, timeout: float, **_: object) -> int:
        nonlocal asked
        asked += 1
        if asked <= live:
            return 0
        await asyncio.sleep(timeout)
        return 1

    async def no_name(self: Any, ip: str, timeout: int = 5) -> None:
        await asyncio.sleep(timeout)  # the DNS server does not answer

    async def refused(ip: str, port: int) -> Any:
        raise ConnectionRefusedError

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", ping)
    monkeypatch.setattr(NetworkScanJob, "_resolve_hostname", no_name)
    monkeypatch.setattr(asyncio, "open_connection", refused)
    job = NetworkScanJob("j", {"subnet": subnet, "timeout": timeout})
    loop = _JumpingLoop()
    try:
        begun = loop.time()
        result = loop.run_until_complete(job.execute())
        took = loop.time() - begun
    finally:
        loop.close()
    assert took <= SCAN_TIMEOUT_SECONDS - 15
    assert result["hosts_responding"] == live
    assert result["hosts_with_ports_not_tried"] == 0


@pytest.mark.parametrize("timeout", [10, 30])
def test_the_last_host_asked_slow_to_ping_and_nameless_ends_in_time(
    monkeypatch: pytest.MonkeyPatch, timeout: int
) -> None:
    """Every host answers at the end of its wait and has no name."""

    async def ping(*args: str, timeout: float, **_: object) -> int:
        await asyncio.sleep(timeout - 0.1)
        return 0

    async def no_name(self: Any, ip: str, timeout: int = 5) -> None:
        await asyncio.sleep(timeout)

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", ping)
    monkeypatch.setattr(NetworkScanJob, "_resolve_hostname", no_name)
    hosts = {10: "10.0.0.0/20", 30: "10.0.0.0/22"}[timeout]
    job = NetworkScanJob(
        "j", {"subnet": hosts, "timeout": timeout, "ports": [], "max_concurrent": 80}
    )
    loop = _JumpingLoop()
    try:
        begun = loop.time()
        loop.run_until_complete(job.execute())
        took = loop.time() - begun
    finally:
        loop.close()
    assert took < SCAN_TIMEOUT_SECONDS
