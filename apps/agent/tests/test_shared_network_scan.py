"""The network_scan job: ping every host of a subnet, and for each that answers,
resolve its name and probe the requested TCP ports.

Ping is the only part stubbed (the image may not grant ICMP); the port probe
connects to real sockets on 127.0.0.1, and the job runs through BaseJob.run, the
way the agent's job processor drives it.
"""

from __future__ import annotations

import asyncio
import errno
import selectors
import socket
import time
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from app.shared.jobs import network_scan
from app.shared.jobs.network_scan import (
    SCAN_TIMEOUT_SECONDS,
    NetworkScanJob,
    NetworkScanParams,
)
from pydantic import ValidationError

pytestmark = pytest.mark.unit


@pytest_asyncio.fixture
async def open_port() -> AsyncIterator[int]:
    """A TCP port on 127.0.0.1 that accepts connections."""

    async def _accept(reader, writer) -> None:
        writer.close()

    server = await asyncio.start_server(_accept, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


def _closed_port() -> int:
    """A port nothing listens on (bound, then released)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Stub ping: 127.0.0.1 answers, every other address does not."""
    commands: list[tuple[str, ...]] = []

    async def _run(*args: str, **_: object) -> int:
        commands.append(args)
        return 0 if args[-1] == "127.0.0.1" else 1

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", _run)
    return commands


async def test_a_responding_host_is_reported_with_its_open_ports(
    pings: list[tuple[str, ...]], open_port: int
) -> None:
    closed = _closed_port()
    job = NetworkScanJob(
        "job-1",
        {"subnet": "127.0.0.0/30", "ports": [open_port, closed], "timeout": 2},
    )

    outcome = await job.run()

    assert outcome["status"] == "completed", outcome
    result = outcome["result"]
    assert result["hosts_scanned"] == 2  # .1 and .2
    assert result["hosts_responding"] == 1
    (host,) = result["discovered_hosts"]
    assert host["ip"] == "127.0.0.1"
    assert host["responds_to_ping"] is True
    assert host["open_ports"] == [open_port]
    assert sorted(cmd[-1] for cmd in pings) == ["127.0.0.1", "127.0.0.2"]
    assert pings[0][:5] == ("ping", "-c", "1", "-W", "2")
    assert job.duration is not None


async def test_an_empty_port_list_pings_only(pings) -> None:
    result = await NetworkScanJob(
        "j", {"subnet": "127.0.0.1/32", "ports": []}
    ).execute()

    assert result["discovered_hosts"][0]["open_ports"] == []


async def test_a_large_subnet_is_scanned_in_slash_24_chunks(pings) -> None:
    result = await NetworkScanJob(
        "j", {"subnet": "127.0.0.0/23", "ports": [], "max_concurrent": 500}
    ).execute()

    assert result["chunks_scanned"] == 2
    assert [c["subnet"] for c in result["chunk_metrics"]] == [
        "127.0.0.0/24",
        "127.0.1.0/24",
    ]
    assert result["hosts_scanned"] == 510
    # .255 and .0 between the two parts are hosts; the network's own two ends are not.
    pinged = {command[-1] for command in pings}
    assert len(pings) == len(pinged) == 510
    assert {"127.0.0.255", "127.0.1.0"} <= pinged
    assert not {"127.0.0.0", "127.0.1.255"} & pinged
    assert [h["ip"] for h in result["discovered_hosts"]] == ["127.0.0.1"]


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"subnet": "not-a-subnet"},
        {"subnet": "10.0.0.0/15"},  # 131072 addresses
        {"subnet": "10.0.0.0/24", "ports": [0]},
        {"subnet": "10.0.0.0/24", "ports": [65536]},
        {"subnet": "10.0.0.0/24", "timeout": 0},
        {"subnet": "10.0.0.0/24", "max_concurrent": 1},
    ],
)
async def test_invalid_parameters_fail_the_job_without_scanning(params, pings) -> None:
    outcome = await NetworkScanJob("j", params).run()

    assert outcome["status"] == "failed"
    assert outcome["result"] is None
    assert "Invalid parameters" in outcome["error"]
    assert pings == []


def test_the_parameter_schema_defaults() -> None:
    params = NetworkScanParams(subnet="192.168.1.0/24")

    assert (params.timeout, params.max_concurrent) == (10, 100)
    assert 22 in params.ports
    with pytest.raises(ValidationError):
        NetworkScanParams(subnet="192.168.1.0/24", ports=[22, 70000])


async def test_a_ping_that_times_out_counts_as_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run(*args: str, **_: object) -> int:
        raise TimeoutError

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", _run)

    assert await NetworkScanJob("j", {})._ping_host("127.0.0.1", 1) is False


@pytest.mark.parametrize("subnet", ["127.0.0.0/30", "127.0.0.0/23"])
@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EMFILE, "Too many open files"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
    ],
)
async def test_a_scan_that_cannot_run_ping_fails_and_says_why(
    error, subnet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host nobody looked at is never reported as down."""

    async def _run(*args: str, **_: object) -> int:
        raise error

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", _run)
    monkeypatch.setattr(network_scan, "_SHORTAGE_WAITS", (0.0,))

    outcome = await NetworkScanJob("j", {"subnet": subnet, "ports": []}).run()

    assert outcome["status"] == "failed"
    assert outcome["result"] is None
    assert "could not run ping" in outcome["error"]
    assert error.strerror in outcome["error"]


async def test_a_passing_shortage_is_waited_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter([OSError(errno.EMFILE, "Too many open files"), None])

    async def _run(*args: str, **_: object) -> int:
        if (error := next(answers)) is not None:
            raise error
        return 0

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", _run)
    monkeypatch.setattr(network_scan, "_SHORTAGE_WAITS", (0.0,))

    assert await NetworkScanJob("j", {})._ping_host("127.0.0.1", 1) is True


async def test_a_port_that_cannot_be_tried_fails_the_scan(
    pings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _connect(*_: object) -> None:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(network_scan.asyncio, "open_connection", _connect)
    monkeypatch.setattr(network_scan, "_SHORTAGE_WAITS", (0.0,))

    outcome = await NetworkScanJob("j", {"subnet": "127.0.0.1/32", "ports": [9]}).run()

    assert outcome["status"] == "failed"
    assert "could not open a connection" in outcome["error"]


async def test_max_concurrent_holds_over_every_part_of_a_large_subnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running = most = 0

    async def _run(*args: str, **_: object) -> int:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.001)
        running -= 1
        return 1

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", _run)

    result = await NetworkScanJob(
        "j", {"subnet": "127.0.0.0/21", "ports": [], "max_concurrent": 50, "timeout": 5}
    ).execute()

    assert result["hosts_scanned"] == 2046
    assert most == 50


async def test_open_connections_are_bounded_over_every_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trying = most = 0

    async def _run(*args: str, **_: object) -> int:
        return 0

    async def _connect(*_: object) -> None:
        nonlocal trying, most
        trying += 1
        most = max(most, trying)
        await asyncio.sleep(0.001)
        trying -= 1
        raise ConnectionRefusedError

    async def _name(*_: object) -> None:
        return None

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", _run)
    monkeypatch.setattr(network_scan.asyncio, "open_connection", _connect)
    monkeypatch.setattr(NetworkScanJob, "_resolve_hostname", _name)

    await NetworkScanJob(
        "j",
        {"subnet": "127.0.0.0/25", "ports": list(range(1, 19)), "max_concurrent": 126},
    ).execute()

    assert most == network_scan.MAX_OPEN_CONNECTIONS


@pytest.mark.parametrize(
    ("params", "fits"),
    [
        ({"subnet": "10.0.0.0/20"}, True),
        ({"subnet": "10.0.0.0/16", "timeout": 4, "max_concurrent": 500}, True),
        ({"subnet": "10.0.0.0/21", "timeout": 5, "max_concurrent": 150}, True),
        ({"subnet": "10.0.0.0/16"}, False),
        ({"subnet": "10.0.0.0/16", "timeout": 5, "max_concurrent": 500}, False),
    ],
)
def test_a_scan_that_cannot_end_in_time_is_refused(params, fits) -> None:
    if fits:
        NetworkScanParams(**params)
        return
    with pytest.raises(ValidationError, match="a scan is stopped after 10"):
        NetworkScanParams(**params)


async def test_windows_pings_with_its_own_flags(
    monkeypatch: pytest.MonkeyPatch, pings
) -> None:
    monkeypatch.setattr(network_scan.platform, "system", lambda: "Windows")

    await NetworkScanJob("j", {})._ping_host("127.0.0.1", 3)

    assert pings == [("ping", "-n", "1", "-w", "3000", "127.0.0.1")]


@pytest.mark.parametrize(
    "error",
    [
        socket.herror("no name"),
        socket.gaierror("no name"),
        OSError("down"),
        RuntimeError("unexpected"),
    ],
)
async def test_a_failed_reverse_lookup_gives_no_hostname(
    error, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _lookup(ip: str):
        raise error

    monkeypatch.setattr(network_scan.socket, "gethostbyaddr", _lookup)

    assert await NetworkScanJob("j", {})._resolve_hostname("127.0.0.1") is None


async def test_a_slow_reverse_lookup_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _slow(ip: str):
        time.sleep(2)
        return ("late", [], [ip])

    monkeypatch.setattr(network_scan.socket, "gethostbyaddr", _slow)

    assert await NetworkScanJob("j", {})._resolve_hostname("127.0.0.1", 1) is None


async def test_a_resolved_name_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        network_scan.socket, "gethostbyaddr", lambda ip: ("printer.lan", [], [ip])
    )

    assert await NetworkScanJob("j", {})._resolve_hostname("10.0.0.9") == "printer.lan"


def test_the_job_names_itself() -> None:
    assert "network_scan" in repr(NetworkScanJob("job-9", {}))


@pytest.mark.parametrize(
    "subnet",
    ["169.254.169.254/32", "169.254.0.0/24", "169.254.0.0/16", "fe80::/120"],
)
def test_a_scan_never_reaches_the_cloud_metadata_range(subnet: str) -> None:
    """The metadata service serves cloud credentials; no sweep has a use for it."""
    with pytest.raises(ValidationError, match="cloud metadata"):
        NetworkScanParams(subnet=subnet)


@pytest.mark.parametrize(
    "subnet", ["192.168.1.0/24", "10.20.0.0/16", "127.0.0.1/32", "169.253.255.0/24"]
)
def test_a_scan_of_a_private_network_is_allowed(subnet: str) -> None:
    """Sweeping the LAN is what scans are for, whatever block_private_networks says."""
    params = NetworkScanParams(subnet=subnet, timeout=4, max_concurrent=500)
    assert params.subnet == subnet


async def test_a_metadata_scan_reaching_the_agent_is_refused_before_any_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    async def no_probe(self, ip: str, *_: object, **__: object) -> None:
        probed.append(ip)

    monkeypatch.setattr(NetworkScanJob, "_scan_single_host", no_probe)
    job = NetworkScanJob(job_id="j1", params={"subnet": "169.254.169.254/32"})

    with pytest.raises(ValueError, match="cloud metadata"):
        await job.execute()
    assert probed == []


@pytest.mark.parametrize(
    "subnet",
    [
        "::ffff:169.254.169.254/128",  # IPv4-mapped: a dual-stack socket reaches it
        "::ffff:169.254.169.0/120",
        "::ffff:a9fe:0/112",  # the whole mapped 169.254.0.0/16
        "64:ff9b::a9fe:a9fe/128",  # NAT64
        "2002:a9fe:a9fe::/112",  # 6to4
    ],
)
def test_an_ipv6_form_carrying_a_metadata_address_is_refused(subnet: str) -> None:
    with pytest.raises(ValidationError, match="cloud metadata"):
        NetworkScanParams(subnet=subnet)


@pytest.mark.parametrize(
    "subnet", ["::ffff:192.168.1.0/120", "64:ff9b::a00:0/120", "2002:c0a8:100::/120"]
)
def test_an_ipv6_form_carrying_a_lan_address_is_allowed(subnet: str) -> None:
    assert NetworkScanParams(subnet=subnet).subnet == subnet


async def test_a_mapped_metadata_scan_is_refused_before_any_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    async def no_probe(self, ip: str, *_: object, **__: object) -> None:
        probed.append(ip)

    monkeypatch.setattr(NetworkScanJob, "_scan_single_host", no_probe)
    job = NetworkScanJob(job_id="j1", params={"subnet": "::ffff:169.254.169.254/128"})

    with pytest.raises(ValueError, match="cloud metadata"):
        await job.execute()
    assert probed == []


# ── A scan ends in time, on a clock that jumps to the next timer ─────────────


class _Jumping(selectors.DefaultSelector):
    """A selector that never waits: it adds the wait it was asked for to `ahead`."""

    ahead = 0.0

    def select(self, timeout: float | None = None) -> Any:
        events = super().select(0)
        if not events and timeout:
            self.ahead += timeout
        return events


class _JumpingLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self.clock = _Jumping()
        super().__init__(self.clock)

    def time(self) -> float:
        return super().time() + self.clock.ahead


@pytest.mark.parametrize(
    ("live", "ports"),
    [(200, 7), (20, 1024), (200, 100), (254, 1024), (1, 1024)],
)
def test_a_scan_ends_in_time_and_names_the_ports_it_did_not_try(
    monkeypatch: pytest.MonkeyPatch, live: int, ports: int
) -> None:
    async def ping(*args: str, **_: object) -> int:
        return 0 if int(args[-1].rsplit(".", 1)[1]) <= live else 1

    tried: dict[str, set[int]] = {}

    async def dropped(ip: str, port: int) -> Any:
        """A firewall that answers ping and drops connections, but for port 1."""
        tried.setdefault(ip, set()).add(port)
        if port > 1:
            await asyncio.sleep(10**6)
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        return None, writer

    async def no_name(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(network_scan, "run_subprocess_no_output", ping)
    monkeypatch.setattr(NetworkScanJob, "_resolve_hostname", no_name)
    monkeypatch.setattr(asyncio, "open_connection", dropped)
    job = NetworkScanJob(
        "j", {"subnet": "192.0.2.0/24", "ports": list(range(1, ports + 1))}
    )
    loop = _JumpingLoop()
    try:
        begun = loop.time()
        result = loop.run_until_complete(job.execute())
        took = loop.time() - begun
    finally:
        loop.close()
    assert result["hosts_responding"] == live
    assert took <= SCAN_TIMEOUT_SECONDS - 15, f"took {took:.0f}s"
    assert result["hosts_not_tried"] == 0
    every = set(range(1, ports + 1))
    cut = 0
    for host in result["discovered_hosts"]:
        # What was found is kept, on every host, and a port nobody tried is named.
        assert host["open_ports"] == [1]
        left = _ports(host.get("ports_not_tried", ""))
        assert left == every - tried[host["ip"]]
        cut += bool(left)
    assert result["hosts_with_ports_not_tried"] == cut
    # Hosts that drop everything are common: seven ports on 200 of them are all tried.
    assert (cut == 0) is (live * ports < 20_000)


async def test_a_host_out_of_time_waits_for_no_connection() -> None:
    """The connections are held by the hosts looked at after it: a host that queued for
    one with each port it has left would keep its own turn from the next for minutes."""
    job = NetworkScanJob("j", {"subnet": "192.0.2.0/24"})
    for _ in range(network_scan.MAX_OPEN_CONNECTIONS):
        await job._connections.acquire()
    now = asyncio.get_running_loop().time()

    scanned = await asyncio.wait_for(
        job._scan_ports("192.0.2.1", list(range(1, 1025)), 10, until=now, share=3), 5
    )

    assert scanned == ([], list(range(1, 1025)))


def _ports(ranges: str) -> set[int]:
    """The ports of `1-3, 7`."""
    found: set[int] = set()
    for part in filter(None, ranges.split(", ")):
        first, _, last = part.partition("-")
        found |= set(range(int(first), int(last or first) + 1))
    return found


async def test_an_address_there_was_no_time_to_ask_is_counted(
    monkeypatch: pytest.MonkeyPatch, pings
) -> None:
    monkeypatch.setattr(network_scan, "SCAN_TIMEOUT_SECONDS", 35)
    result = await NetworkScanJob(
        "j", {"subnet": "127.0.0.0/29", "ports": [], "timeout": 10}
    ).execute()
    assert result["hosts_scanned"] == result["hosts_not_tried"] == 6
    assert result["hosts_responding"] == 0
