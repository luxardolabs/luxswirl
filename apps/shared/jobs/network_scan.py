"""
Network scan job - discover hosts on a subnet.

Performs:
- ICMP ping sweep to find responsive hosts
- Optional port scanning on discovered hosts
- Hostname resolution via reverse DNS
"""

import asyncio
import contextlib
import errno
import ipaddress
import platform
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..ssrf import network_cloud_metadata_overlap
from ..subprocess_safe import get_subprocess_config, run_subprocess_no_output
from .base import BaseJob


def _subnets_of(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network, prefix: int
) -> Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The /prefix subnets of ``network``, typed for either address family."""
    if isinstance(network, ipaddress.IPv4Network):
        return list(network.subnets(new_prefix=prefix))
    return list(network.subnets(new_prefix=prefix))


# The most addresses one scan takes: a /16.
MAX_SCAN_ADDRESSES = 65536

# The most hosts one scan looks at at once.
MAX_CONCURRENT_HOSTS = 500

# The most ports one scan probes on each host.
MAX_SCAN_PORTS = 1024

# The longest a scan may run, in seconds.
SCAN_TIMEOUT_SECONDS = 600

# A scan starts nothing it could not finish this many seconds before that limit, so it always
# ends in time to send what it found.
_CLOSING_SECONDS = 30

# The most TCP connections one scan has open at once, over all its hosts. With the 500 hosts a
# scan may ping at once, it stays under 1,024 open files, the usual limit of a process.
MAX_OPEN_CONNECTIONS = 256

# What the agent's own machine answers when it has nothing left to look with: open files,
# processes, memory, buffers or local ports. It says nothing about the host asked for.
_SHORTAGES = frozenset(
    {
        errno.EMFILE,
        errno.ENFILE,
        errno.EAGAIN,
        errno.ENOMEM,
        errno.ENOBUFS,
        errno.EADDRNOTAVAIL,
    }
)

# How long to wait, in seconds, before each new try after a shortage.
_SHORTAGE_WAITS = (0.2, 1.0, 3.0)


class ScanIncompleteError(RuntimeError):
    """The agent could not look at a host, so the scan cannot say what is there."""


def _first(group: BaseExceptionGroup[ScanIncompleteError]) -> ScanIncompleteError:
    """One of a group's errors, which all say the same: the agent ran short."""
    for error in group.exceptions:
        return _first(error) if isinstance(error, BaseExceptionGroup) else error
    raise AssertionError("unreachable: a group holds an error")


async def _looked[T](look: Callable[[], Awaitable[T]], what: str) -> T:
    """The answer of ``look``, tried again while the agent's machine is short of something.

    Raises:
        ScanIncompleteError: if the shortage lasts
        OSError: any other error, the network's own answer
    """
    for wait in _SHORTAGE_WAITS:
        try:
            return await look()
        except OSError as e:
            if e.errno not in _SHORTAGES:
                raise
        await asyncio.sleep(wait)
    try:
        return await look()
    except OSError as e:
        if e.errno not in _SHORTAGES:
            raise
        raise ScanIncompleteError(
            f"The agent could not {what} ({e.strerror}), so the scan was stopped: its results "
            "would show hosts as down that nobody looked at. Lower max_concurrent, or raise "
            "the agent's limits"
        ) from e


def _port_ranges(ports: Sequence[int]) -> str:
    """Ports in words, each run of them as one range: ``22, 8000-8100``."""
    ranges: list[list[int]] = []
    for port in sorted(ports):
        if ranges and port == ranges[-1][1] + 1:
            ranges[-1][1] = port
        else:
            ranges.append([port, port])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


class NetworkScanParams(BaseModel):
    """
    Parameter schema for network_scan job.

    Defines all configurable parameters with types, defaults, validation, and documentation.
    A parameter it does not name is refused, so a misspelt one is never a silent default.
    """

    model_config = ConfigDict(extra="forbid")

    subnet: str = Field(
        ...,  # Required field
        description="Network to scan in CIDR notation",
        json_schema_extra={"examples": ["192.168.1.0/24", "10.0.0.0/16"]},
    )

    timeout: int = Field(
        10,
        ge=1,
        le=30,
        description="How long to wait for each answer, in seconds: of a host's ping, its DNS name, and each of its ports. Default 10s works for most networks.",
    )

    ports: list[int] = Field(
        default=[22, 80, 443, 3306, 5432, 8080, 8443],
        max_length=MAX_SCAN_PORTS,
        description="TCP ports to scan on discovered hosts (empty list = ping only)",
    )

    max_concurrent: int = Field(
        100,
        ge=10,
        le=MAX_CONCURRENT_HOSTS,
        description="Maximum concurrent host scans (higher = faster but more CPU/network load)",
    )

    @field_validator("subnet")
    @classmethod
    def validate_subnet(cls, v: str) -> str:
        """Validate CIDR notation, size, and that it stays out of cloud metadata.

        A scan may sweep private networks (that is its purpose, so the
        block-private-networks setting does not apply), but never the cloud
        metadata / link-local range, which serves cloud credentials.
        """
        try:
            network = ipaddress.ip_network(v, strict=False)
        except ValueError as e:
            raise ValueError(f"Invalid subnet CIDR notation: {e}") from e
        if network.num_addresses > MAX_SCAN_ADDRESSES:
            raise ValueError(
                f"Network too large ({network.num_addresses} hosts). Maximum is 65536 (/16)"
            )
        blocked = network_cloud_metadata_overlap(network)
        if blocked is not None:
            raise ValueError(
                f"{network} reaches {blocked}, the cloud metadata / link-local "
                "range, which network scans never reach"
            )
        return v

    @field_validator("ports")
    @classmethod
    def validate_ports(cls, v: list[int]) -> list[int]:
        """Validate port numbers, each scanned once."""
        if v:
            for port in v:
                if not (1 <= port <= 65535):
                    raise ValueError(
                        f"Invalid port number: {port}. Must be between 1 and 65535"
                    )
        return list(dict.fromkeys(v))

    @model_validator(mode="after")
    def validate_duration(self) -> NetworkScanParams:
        """Refuse a scan that cannot end in time when most addresses are silent, as they are
        in most networks: each silent one is waited on for the whole ``timeout``."""
        hosts = ipaddress.ip_network(self.subnet, strict=False).num_addresses
        seconds = hosts * self.timeout / self.max_concurrent
        if seconds > SCAN_TIMEOUT_SECONDS:
            raise ValueError(
                f"Scanning {hosts} addresses, {self.max_concurrent} at once with a "
                f"{self.timeout}s timeout, can take {seconds / 60:.0f} minutes, and a scan is "
                f"stopped after {SCAN_TIMEOUT_SECONDS // 60}. Scan a smaller subnet, raise "
                "max_concurrent or lower timeout"
            )
        return self


def params_to_scan(subnet: str) -> dict[str, Any]:
    """The params that scan ``subnet`` within the time a scan may run: the subnet alone
    where the defaults do, else with the most hosts at once and the longest timeout per
    host that still fits."""
    fields = NetworkScanParams.model_fields
    timeout: int = fields["timeout"].default
    hosts = ipaddress.ip_network(subnet, strict=False).num_addresses
    if hosts * timeout / fields["max_concurrent"].default <= SCAN_TIMEOUT_SECONDS:
        return {"subnet": subnet}
    return {
        "subnet": subnet,
        "max_concurrent": MAX_CONCURRENT_HOSTS,
        "timeout": max(
            1, min(timeout, SCAN_TIMEOUT_SECONDS * MAX_CONCURRENT_HOSTS // hosts)
        ),
    }


class NetworkScanJob(BaseJob):
    """
    Network scanner job.

    Scans a subnet for responsive hosts and optionally probes common ports.

    Job-level configuration:
    - default_timeout_seconds: Maximum time for entire scan operation
    - params_schema: Pydantic model defining parameter structure
    """

    job_type = "network_scan"
    params_schema = NetworkScanParams

    # Job-level timeout: Maximum time for ENTIRE scan (not per-host)
    default_timeout_seconds = SCAN_TIMEOUT_SECONDS

    # Execution requirements
    requires_agent = True  # Cannot run on server (needs ping, network access)

    # Display metadata
    display_name = "Network Scan"
    display_description = "Scan a subnet to discover active hosts and open ports"

    def __init__(self, job_id: str, params: dict[str, Any]):
        super().__init__(job_id, params)
        self._connections = asyncio.Semaphore(MAX_OPEN_CONNECTIONS)
        # The event loop's time by which the scan has stopped looking.
        self._deadline = float("inf")
        self._hosts_not_tried = 0

    @staticmethod
    def _time_for(timeout: int, deadline: float) -> bool:
        """Whether something that takes up to ``timeout`` ends by ``deadline``."""
        return asyncio.get_running_loop().time() + timeout <= deadline

    async def _scan_hosts(
        self,
        hosts: Sequence[str],
        at_once: asyncio.Semaphore,
        timeout: int,
    ) -> list[dict[str, Any]]:
        """The hosts that answer. ``at_once`` is the whole scan's, whatever part this is.
        One there is no time left to ask is counted in ``_hosts_not_tried``."""
        found: list[dict[str, Any]] = []

        async def scan_host(ip: str) -> None:
            async with at_once:
                if not self._time_for(timeout, self._deadline):
                    self._hosts_not_tried += 1
                    return
                result = await self._scan_single_host(ip, timeout)
            if result:
                found.append(result)

        # A group, so the first host that cannot be looked at ends the others too.
        async with asyncio.TaskGroup() as group:
            for ip in hosts:
                group.create_task(scan_host(ip))
        return found

    async def execute(self) -> dict[str, Any]:
        """
        Execute network scan.

        Uses params_schema for validation and default values. Every address is asked
        first, then the ports of the hosts that answered are tried, in the time left:
        a scan ends in time with what it found, and names what it did not try.

        Returns:
            Dictionary with scan results:
            {
                "discovered_hosts": [
                    {
                        "ip": "192.168.1.10",
                        "hostname": "printer.local",
                        "responds_to_ping": true,
                        "open_ports": [80, 443],
                        "ports_not_tried": "8000-8100"  # only where there are some
                    },
                    ...
                ],
                "scan_duration_seconds": 12.5,
                "hosts_scanned": 254,
                "hosts_responding": 12,
                "hosts_not_tried": 0,  # addresses there was no time to ask
                "hosts_with_ports_not_tried": 0
            }
        """
        scan_start_time = time.time()
        self._deadline = (
            asyncio.get_running_loop().time() + SCAN_TIMEOUT_SECONDS - _CLOSING_SECONDS
        )

        # Validate parameters using Pydantic schema
        try:
            params = self.params_schema(**self.params)
        except Exception as e:
            raise ValueError(f"Invalid parameters: {e}") from e

        subnet = params.subnet
        timeout = params.timeout
        ports = params.ports
        max_concurrent = params.max_concurrent

        # Parse subnet
        try:
            network = ipaddress.ip_network(subnet, strict=False)
        except ValueError as e:
            raise ValueError(f"Invalid subnet: {subnet} - {e}") from e

        # Limit network size for safety
        if network.num_addresses > MAX_SCAN_ADDRESSES:
            raise ValueError(
                f"Network too large ({network.num_addresses} hosts). Maximum is 65536 (/16)"
            )

        self.logger.info(
            "Scanning network",
            extra={
                "subnet": subnet,
                "host_count": network.num_addresses,
                "max_concurrent": max_concurrent,
                "timeout_seconds": timeout,
            },
        )

        # One count of hosts for the whole scan, however many parts it is split into
        at_once = asyncio.Semaphore(max_concurrent)

        # Large networks are reported by /24
        chunk_metrics = None
        if network.prefixlen < 24 and network.num_addresses > 256:
            total_ips = network.num_addresses - 2  # Exclude network and broadcast
            chunks = list(network.subnets(new_prefix=24))
            self.logger.info(
                "Large network detected",
                extra={"subnet": subnet, "prefix_length": network.prefixlen},
            )
            self.logger.info(
                "Total IPs to scan",
                extra={"total_ips": total_ips, "chunk_count": len(chunks)},
            )
            self.logger.info(
                "Scanning all subnets in parallel",
                extra={
                    "chunk_count": len(chunks),
                    "max_concurrent": max_concurrent,
                },
            )
            try:
                discovered_hosts, chunk_metrics = await self._scan_chunked(
                    network, timeout, at_once
                )
            except* ScanIncompleteError as incomplete:
                raise _first(incomplete) from None
            hosts_count = total_ips
        else:
            # Small network - scan directly
            hosts = [str(ip) for ip in network.hosts()]
            try:
                discovered_hosts = await self._scan_hosts(hosts, at_once, timeout)
            except* ScanIncompleteError as incomplete:
                raise _first(incomplete) from None
            hosts_count = len(hosts)

        if ports:
            try:
                await self._scan_ports_of(
                    discovered_hosts, at_once, max_concurrent, timeout, ports
                )
            except* ScanIncompleteError as incomplete:
                raise _first(incomplete) from None

        # Sort by IP
        discovered_hosts.sort(key=lambda x: ipaddress.ip_address(x["ip"]))

        # DNS resolution summary
        hosts_with_dns = len([h for h in discovered_hosts if h.get("hostname")])
        hosts_without_dns = len([h for h in discovered_hosts if not h.get("hostname")])

        self.logger.info(
            "Scan complete",
            extra={
                "discovered_count": len(discovered_hosts),
                "total_hosts": hosts_count,
            },
        )
        self.logger.info(
            "DNS Resolution",
            extra={
                "hosts_with_dns": hosts_with_dns,
                "hosts_without_dns": hosts_without_dns,
            },
        )

        # Log sample of failed DNS lookups
        if hosts_without_dns > 0:
            failed_samples = [
                h["ip"] for h in discovered_hosts if not h.get("hostname")
            ][:5]
            self.logger.info(
                "Sample IPs without DNS",
                extra={"sample_ips": failed_samples},
            )

        # Calculate actual scan duration
        scan_duration = time.time() - scan_start_time

        result = {
            "discovered_hosts": discovered_hosts,
            "scan_duration_seconds": scan_duration,
            "hosts_scanned": hosts_count,
            "hosts_responding": len(discovered_hosts),
            "hosts_not_tried": self._hosts_not_tried,
            "hosts_with_ports_not_tried": sum(
                1 for host in discovered_hosts if host.get("ports_not_tried")
            ),
            "subnet": subnet,
            "scan_params": {
                "timeout": timeout,
                "ports": ports,
                "max_concurrent": max_concurrent,
            },
        }

        # Add chunk metrics if we did parallel chunked scanning
        if chunk_metrics:
            result["chunk_metrics"] = chunk_metrics
            result["chunks_scanned"] = len(chunk_metrics)

        return result

    async def _scan_chunked(
        self,
        network: ipaddress.IPv4Network | ipaddress.IPv6Network,
        timeout: int,
        at_once: asyncio.Semaphore,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        Scan a large network by breaking it into /24 chunks and scanning in parallel.

        Args:
            network: The large network to scan
            timeout: Ping timeout
            at_once: The whole scan's count of hosts being looked at

        Returns:
            List of all discovered hosts across all chunks
        """
        # Break network into /24 subnets
        chunks = _subnets_of(network, 24)
        edges = {network.network_address, network.broadcast_address}
        start_time = time.time()

        self.logger.info(
            "Starting parallel scan of /24 subnets",
            extra={"chunk_count": len(chunks)},
        )

        # Track progress and metrics
        completed_chunks = 0
        total_discovered = 0
        chunk_metrics: list[dict[str, Any]] = []

        async def scan_chunk(
            chunk_network: ipaddress.IPv4Network | ipaddress.IPv6Network,
            chunk_index: int,
        ) -> list[dict[str, Any]]:
            """Scan a single /24 chunk."""
            nonlocal completed_chunks, total_discovered

            chunk_start = time.time()
            self.logger.info(
                "Starting subnet chunk",
                extra={
                    "chunk_index": chunk_index + 1,
                    "total_chunks": len(chunks),
                    "chunk_network": str(chunk_network),
                },
            )

            # Only the whole network's first and last address are no host's: a .0 or .255
            # inside it is one like any other.
            hosts = [str(ip) for ip in chunk_network if ip not in edges]
            chunk_hosts = await self._scan_hosts(hosts, at_once, timeout)

            chunk_duration = time.time() - chunk_start
            completed_chunks += 1
            total_discovered += len(chunk_hosts)

            # Store chunk metrics
            chunk_metrics.append(
                {
                    "subnet": str(chunk_network),
                    "duration_seconds": round(chunk_duration, 2),
                    "hosts_scanned": len(hosts),
                    "hosts_found": len(chunk_hosts),
                }
            )

            self.logger.info(
                "Subnet chunk complete",
                extra={
                    "chunk_index": chunk_index + 1,
                    "total_chunks": len(chunks),
                    "chunk_network": str(chunk_network),
                    "chunk_duration_seconds": round(chunk_duration, 1),
                    "chunk_hosts_found": len(chunk_hosts),
                    "chunk_hosts_total": len(hosts),
                    "completed_chunks": completed_chunks,
                    "total_discovered": total_discovered,
                },
            )
            return chunk_hosts

        # Scan all chunks concurrently
        self.logger.info(
            "Scanning chunks concurrently",
            extra={"chunk_count": len(chunks)},
        )
        async with asyncio.TaskGroup() as group:
            parts = [
                group.create_task(scan_chunk(chunk, i))
                for i, chunk in enumerate(chunks)
            ]
        all_hosts = [host for part in parts for host in part.result()]

        total_duration = time.time() - start_time
        self.logger.info(
            "Parallel scan complete",
            extra={
                "total_duration_seconds": round(total_duration, 1),
                "total_hosts": len(all_hosts),
                "subnet_count": len(chunks),
            },
        )

        # Sort chunk metrics by subnet for readability
        chunk_metrics.sort(key=lambda x: ipaddress.ip_network(x["subnet"]))

        return all_hosts, chunk_metrics

    async def _scan_single_host(
        self,
        ip: str,
        timeout: int,
    ) -> dict[str, Any] | None:
        """
        Ask one address whether a host is there, and its name.

        Args:
            ip: IP address to scan
            timeout: Ping timeout in seconds

        Returns:
            Host info dict if responsive, None otherwise
        """
        # Try ping
        responds_to_ping = await self._ping_host(ip, timeout)

        if not responds_to_ping:
            # Skip if host doesn't respond to ping
            return None

        # Resolve hostname
        hostname = await self._resolve_hostname(ip, timeout)

        return {
            "ip": ip,
            "hostname": hostname,
            "responds_to_ping": responds_to_ping,
            "open_ports": [],
        }

    async def _ping_host(self, ip: str, timeout: int) -> bool:
        """
        Ping a host to check if it's responsive.

        Args:
            ip: IP address
            timeout: Timeout in seconds

        Returns:
            True if host responds, False otherwise

        Raises:
            ScanIncompleteError: if ping could not be run, which says nothing of the host
        """
        subprocess_config = get_subprocess_config({})

        # Build platform-specific ping command
        system = platform.system().lower()

        if system == "windows":
            cmd = ["ping", "-n", "1", "-w", str(timeout * 1000), ip]
        else:
            # Linux, macOS, etc.
            cmd = ["ping", "-c", "1", "-W", str(timeout), ip]

        try:
            returncode = await _looked(
                lambda: run_subprocess_no_output(
                    *cmd,
                    timeout=float(timeout),
                    grace_seconds=subprocess_config["grace_seconds"],
                    kill_timeout=subprocess_config["kill_timeout"],
                ),
                "run ping",
            )
        except TimeoutError:
            return False
        except OSError as e:
            raise ScanIncompleteError(
                f"The agent could not run ping ({e.strerror or type(e).__name__})"
            ) from e
        return returncode == 0

    async def _resolve_hostname(self, ip: str, timeout: int = 5) -> str | None:
        """
        Resolve IP to hostname via reverse DNS.

        Args:
            ip: IP address
            timeout: DNS lookup timeout in seconds

        Returns:
            Hostname or None if not resolvable
        """
        try:
            self.logger.debug("Starting DNS lookup", extra={"ip": ip})
            # Run blocking gethostbyaddr in thread pool
            loop = asyncio.get_event_loop()
            hostname, _, _ = await asyncio.wait_for(
                loop.run_in_executor(None, socket.gethostbyaddr, ip),
                timeout=float(timeout),
            )
            self.logger.debug(
                "DNS SUCCESS",
                extra={"ip": ip, "hostname": hostname},
            )
            return hostname
        except socket.herror:
            self.logger.debug(
                "DNS herror",
                extra={"ip": ip},
                exc_info=True,
            )
            return None
        except socket.gaierror:
            self.logger.debug(
                "DNS gaierror",
                extra={"ip": ip},
                exc_info=True,
            )
            return None
        except TimeoutError:
            self.logger.warning(
                "DNS TIMEOUT",
                extra={"ip": ip, "timeout_seconds": timeout},
            )
            return None
        except OSError:
            self.logger.debug(
                "DNS OSError",
                extra={"ip": ip},
                exc_info=True,
            )
            return None
        except Exception:
            self.logger.exception(
                "DNS unexpected error",
                extra={"ip": ip},
            )
            return None

    async def _scan_ports_of(
        self,
        found: Sequence[dict[str, Any]],
        at_once: asyncio.Semaphore,
        max_concurrent: int,
        timeout: int,
        ports: list[int],
    ) -> None:
        """Fill in ``open_ports`` of each host of ``found``, and ``ports_not_tried`` of
        one whose ports there was no time to try.

        The hosts looked at at once share the open connections evenly, and those that
        wait their turn after them share the time left evenly, so ports that never
        answer on one host cost no other host its own."""
        together = max(1, min(max_concurrent, len(found)))
        begun = asyncio.get_running_loop().time()
        turns = -(-len(found) // together)

        async def scan(host: dict[str, Any], turn: int) -> None:
            async with at_once:
                open_ports, not_tried = await self._scan_ports(
                    host["ip"],
                    ports,
                    timeout,
                    until=begun + (self._deadline - begun) * turn / turns,
                    share=-(-MAX_OPEN_CONNECTIONS // together),
                )
            host["open_ports"] = open_ports
            if not_tried:
                host["ports_not_tried"] = _port_ranges(not_tried)

        async with asyncio.TaskGroup() as group:
            for index, host in enumerate(found):
                group.create_task(scan(host, index // together + 1))

    async def _scan_ports(
        self,
        ip: str,
        ports: list[int],
        timeout: int,
        *,
        until: float = float("inf"),
        share: int = MAX_OPEN_CONNECTIONS,
    ) -> tuple[list[int], list[int]]:
        """
        Scan ports on a host.

        Args:
            ip: IP address
            ports: List of ports to check
            timeout: Connection timeout in seconds
            until: The event loop's time by which this host is done
            share: How many of the scan's connections it may have open at once

        Returns:
            The open ports, and those there was no time to try

        Raises:
            ScanIncompleteError: if a connection could not be tried
        """
        open_ports: list[int] = []
        not_tried: list[int] = []
        mine = asyncio.Semaphore(share)

        async def check_port(port: int) -> None:
            """Check if a single port is open."""
            async with mine:
                # Asked before it queues for a connection too: the hosts looked at next
                # hold those, and wait for this one to be done.
                if not self._time_for(timeout, until):
                    not_tried.append(port)
                    return
                async with self._connections:
                    if not self._time_for(timeout, until):
                        not_tried.append(port)
                        return
                    try:
                        _, writer = await _looked(
                            lambda: asyncio.wait_for(
                                asyncio.open_connection(ip, port), timeout=timeout
                            ),
                            "open a connection",
                        )
                    except OSError:
                        # Closed or filtered: refused, unreachable or no answer in time
                        return
                    open_ports.append(port)
                    writer.close()
                    with contextlib.suppress(OSError):
                        await asyncio.wait_for(writer.wait_closed(), timeout=1)

        async with asyncio.TaskGroup() as group:
            for port in ports:
                group.create_task(check_port(port))

        return sorted(open_ports), not_tried
