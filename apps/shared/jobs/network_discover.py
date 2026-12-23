"""
Network discovery job - discover agent's network topology.

Returns information about the agent's network interfaces, making it easy
for users to choose which networks to scan.
"""

import array
import asyncio
import fcntl
import ipaddress
import os
import re
import socket
import struct
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from ..subprocess_safe import get_subprocess_config, run_subprocess_safely
from .base import BaseJob
from .network_scan import MAX_SCAN_ADDRESSES

# What is said of a suggested network the agent could not see the size of.
_ASSUMED = (
    "A guess: the agent could not read its network's netmask, so a /24 is assumed. "
    "Check the network's real size before you scan it."
)

# The names Docker gives the bridges it makes on a host.
_DOCKER_BRIDGE = re.compile(r"docker0|docker_gwbridge|br-[0-9a-f]{12}")

# Linux's ethtool request for an interface's driver, which needs no privilege
# (linux/sockios.h, linux/ethtool.h): its command, then 32 bytes for the name.
_SIOCETHTOOL = 0x8946
_ETHTOOL_GDRVINFO = 0x00000003


def interface_driver(name: str) -> str | None:
    """The kernel driver behind a network interface (``veth``, ``macvlan``,
    ``e1000e``), or None when the kernel names none."""
    info = array.array("B", struct.pack("=I192x", _ETHTOOL_GDRVINFO))
    address, _ = info.buffer_info()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            fcntl.ioctl(
                sock, _SIOCETHTOOL, struct.pack("16sP16x", name.encode(), address)
            )
    except OSError:
        return None
    return info.tobytes()[4:36].split(b"\0")[0].decode(errors="replace") or None


def suggest_scan(ip: str, cidr: str, *, netmask_known: bool) -> dict[str, Any]:
    """The scan suggested for an interface: its whole network when the agent read the
    netmask and one scan takes it all, and whether it is a guess.

    Raises:
        ValueError: ``cidr`` or ``ip`` is not an address
    """
    network = ipaddress.ip_network(cidr, strict=False)
    if not netmask_known:
        return {
            "suggested_scan": str(network),
            "suggested_scan_guessed": True,
            "suggested_scan_note": _ASSUMED,
        }
    if network.num_addresses <= MAX_SCAN_ADDRESSES:
        return {
            "suggested_scan": str(network),
            "suggested_scan_guessed": False,
            "suggested_scan_note": None,
        }
    return {
        "suggested_scan": str(ipaddress.ip_network(f"{ip}/24", strict=False)),
        "suggested_scan_guessed": False,
        "suggested_scan_note": (
            f"A part of the network: {network} is larger than one scan takes (a /16), "
            "so this is the /24 the agent is in."
        ),
    }


class NetworkDiscoverParams(BaseModel):
    """
    Parameter schema for network_discover job.

    This job requires no parameters - it automatically discovers the agent's network topology.
    """

    model_config = ConfigDict(extra="forbid")


class NetworkDiscoverJob(BaseJob):
    """
    Network topology discovery job.

    Analyzes the agent's network interfaces and returns information
    about available networks for scanning.

    Job-level configuration:
    - default_timeout_seconds: Maximum time for discovery operation
    - params_schema: Pydantic model (empty - no params required)
    """

    job_type = "network_discover"
    params_schema = NetworkDiscoverParams

    # Job-level timeout: Network discovery is typically fast (< 5 seconds)
    default_timeout_seconds = 30

    # Execution requirements
    requires_agent = True  # Cannot run on server (needs network interface access)

    # Display metadata
    display_name = "Network Discovery"
    display_description = (
        "Discover the agent's network topology and suggest scan targets"
    )

    async def execute(self) -> dict[str, Any]:
        """
        Discover network topology.

        Returns:
            Dictionary with network interface information:
            {
                "interfaces": [
                    {
                        "name": "eth0",
                        "ip": "192.168.1.100",
                        "netmask": "255.255.255.0",
                        "cidr": "192.168.1.0/24",
                        "gateway": "192.168.1.1",
                        "is_up": true,
                        "suggested_scan": "192.168.1.0/24",
                        "suggested_scan_guessed": false,
                        "suggested_scan_note": null
                    }
                ],
                "hostname": "agent-host",
                "default_gateway": "192.168.1.1",
                "duration_seconds": 1.23
            }
        """
        start_time = time.time()
        self.logger.info("Discovering network topology")

        interfaces = []
        hostname = socket.gethostname()
        default_gateway = None
        is_containerized = self._is_containerized()
        arp_neighbors = []

        # Try multiple methods to get default gateway
        real_gateway = None
        docker_gateway = None

        try:
            default_gateway = await self._get_default_gateway()
        except Exception:
            self.logger.debug("Could not get gateway via 'ip route'", exc_info=True)

        if not default_gateway:
            try:
                default_gateway = await self._get_default_gateway_from_proc()
            except Exception:
                self.logger.debug(
                    "Could not get gateway from /proc/net/route", exc_info=True
                )

        # Get network interfaces
        try:
            interfaces = await self._get_interfaces_linux()
        except Exception:
            self.logger.warning(
                "Could not get interfaces via 'ip' command",
                exc_info=True,
            )
            # Fallback to socket-based detection
            interfaces = await self._get_interfaces_fallback()

        docker_interfaces = [
            iface
            for iface in interfaces
            if self._is_docker_interface(iface["name"], is_containerized)
        ]

        # A gateway on Docker's own network is Docker's, not the LAN's
        if default_gateway and self._holds(docker_interfaces, default_gateway):
            docker_gateway = default_gateway
            self.logger.info(
                "Found Docker bridge gateway",
                extra={"docker_gateway": docker_gateway},
            )

            # Try to discover the real gateway beyond Docker using TTL tracing
            try:
                real_gateway = await self._discover_real_gateway_via_ttl()
                if real_gateway:
                    default_gateway = real_gateway  # Use real gateway as primary
            except Exception:
                self.logger.debug(
                    "Could not discover real gateway via TTL", exc_info=True
                )

        # Get ARP table for active network detection
        try:
            arp_neighbors = await self._get_arp_table()
            if arp_neighbors:
                self.logger.info(
                    "Found active neighbors in ARP table",
                    extra={"neighbor_count": len(arp_neighbors)},
                )
        except Exception:
            self.logger.debug("Could not read ARP table", exc_info=True)

        # Filter and enrich interface data
        filtered_interfaces = []

        for iface in interfaces:
            # Skip loopback
            if iface.get("ip", "").startswith("127."):
                continue

            # Skip link-local
            if iface.get("ip", "").startswith("169.254."):
                continue

            # Skip Docker's own networks
            if iface in docker_interfaces:
                continue

            # Add suggested scan range
            cidr = iface.get("cidr")
            if cidr:
                try:
                    network = ipaddress.ip_network(cidr, strict=False)
                    iface.update(
                        suggest_scan(
                            iface["ip"],
                            cidr,
                            netmask_known=not iface.get("netmask_assumed"),
                        )
                    )
                    iface["network_size"] = network.num_addresses
                    iface["is_docker_bridge"] = False

                    # Check if this network has the gateway (probably the real network)
                    if default_gateway:
                        try:
                            if ipaddress.ip_address(default_gateway) in network:
                                iface["has_gateway"] = True
                                iface["priority"] = 100  # Highest priority
                        except Exception:
                            pass

                except ValueError:
                    pass

            filtered_interfaces.append(iface)

        # Sort by priority (networks with gateways first)
        filtered_interfaces.sort(key=lambda x: x.get("priority", 0), reverse=True)

        self.logger.info(
            "Discovered scannable networks",
            extra={
                "scannable_count": len(filtered_interfaces),
                "docker_bridges_filtered": len(docker_interfaces),
            },
        )

        # Calculate execution duration
        duration = time.time() - start_time

        result = {
            "hostname": hostname,
            "default_gateway": default_gateway,
            "interfaces": filtered_interfaces,
            "total_interfaces": len(filtered_interfaces),
            "is_containerized": is_containerized,
            "arp_neighbors": arp_neighbors,
            "duration_seconds": duration,
        }

        # If we discovered a real gateway via TTL, include it in raw data
        if real_gateway:
            result["real_gateway"] = real_gateway
            result["docker_gateway"] = docker_gateway

        # Return raw data - let the server do the intelligence/inference
        return result

    async def _get_default_gateway(self) -> str | None:
        """Get the default gateway IP address."""
        subprocess_config = get_subprocess_config({})
        cmd_timeout = 5  # Default timeout for subprocess commands

        try:
            # Try 'ip route' on Linux
            returncode, stdout, _ = await run_subprocess_safely(
                "ip",
                "route",
                "show",
                "default",
                timeout=float(cmd_timeout),
                capture_output=True,
                grace_seconds=subprocess_config["grace_seconds"],
                kill_timeout=subprocess_config["kill_timeout"],
            )

            if returncode == 0:
                output = (stdout or b"").decode().strip()
                # Parse: "default via 192.168.1.1 dev eth0"
                parts = output.split()
                if "via" in parts:
                    idx = parts.index("via")
                    if idx + 1 < len(parts):
                        return parts[idx + 1]
        except Exception:
            pass

        try:
            # Try 'route' on Mac/BSD
            returncode, stdout, _ = await run_subprocess_safely(
                "route",
                "-n",
                "get",
                "default",
                timeout=float(cmd_timeout),
                capture_output=True,
                grace_seconds=subprocess_config["grace_seconds"],
                kill_timeout=subprocess_config["kill_timeout"],
            )

            if returncode == 0:
                output = (stdout or b"").decode()
                for line in output.split("\n"):
                    if "gateway:" in line.lower():
                        return line.split(":")[-1].strip()
        except Exception:
            pass

        return None

    async def _get_default_gateway_from_proc(self) -> str | None:
        """Get default gateway by parsing /proc/net/route."""
        try:
            # procfs is memory-backed, but this runs inside a scheduled async
            # job alongside the rest of the loop — read it off-thread so the
            # discovery sweep cannot stall anything else.
            route_table = await asyncio.to_thread(Path("/proc/net/route").read_text)
            for line in route_table.splitlines():
                fields = line.strip().split()
                if len(fields) < 3:
                    continue
                # Check if destination is 00000000 (default route)
                if fields[1] == "00000000":
                    # Gateway is in hex, little-endian format
                    gateway_hex = fields[2]
                    # Convert hex to IP (reverse byte order)
                    gateway_int = int(gateway_hex, 16)
                    return socket.inet_ntoa(struct.pack("<L", gateway_int))
        except Exception:
            self.logger.debug("Could not parse /proc/net/route", exc_info=True)
        return None

    async def _discover_real_gateway_via_ttl(self) -> str | None:
        """
        Discover the real gateway beyond Docker by using TTL-based tracing.

        Sends ping with TTL=2 to external IP (8.8.8.8) and parses the
        "Time to live exceeded" response to find the real gateway.
        """
        subprocess_config = get_subprocess_config({})
        cmd_timeout = 5  # Default timeout for subprocess commands

        try:
            # Ping Google DNS with TTL=2 to get second hop (real gateway)
            returncode, stdout, _ = await run_subprocess_safely(
                "ping",
                "-c",
                "1",
                "-t",
                "2",
                "8.8.8.8",
                timeout=float(cmd_timeout),
                capture_output=True,
                grace_seconds=subprocess_config["grace_seconds"],
                kill_timeout=subprocess_config["kill_timeout"],
            )

            output = (stdout or b"").decode()

            # Parse output for "From X.X.X.X icmp_seq=1 Time to live exceeded"
            for line in output.split("\n"):
                if "Time to live exceeded" in line or "TTL exceeded" in line:
                    # Extract IP from "From 10.10.0.1 icmp_seq=1 ..."
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] == "From":
                        gateway_ip = parts[1]
                        # Validate it's an IP address
                        try:
                            ipaddress.ip_address(gateway_ip)
                            self.logger.info(
                                "Discovered real gateway via TTL trace",
                                extra={"gateway_ip": gateway_ip},
                            )
                            return gateway_ip
                        except ValueError:
                            continue
        except Exception:
            self.logger.debug("TTL-based gateway discovery failed", exc_info=True)

        return None

    async def _get_arp_table(self) -> list[str]:
        """Get list of IPs from ARP table (active network neighbors)."""
        ips = []
        try:
            arp_table = await asyncio.to_thread(Path("/proc/net/arp").read_text)
            for line in arp_table.splitlines():
                if line.startswith("IP"):  # Skip header
                    continue
                fields = line.strip().split()
                if not fields:
                    continue
                ip = fields[0]
                # Basic IP validation
                if "." in ip and not ip.startswith("0."):
                    ips.append(ip)
        except Exception:
            self.logger.debug("Could not read ARP table", exc_info=True)
        return ips

    def _is_docker_interface(self, name: str, is_containerized: bool) -> bool:
        """Whether an interface is on Docker's own network, by what it is: a bridge
        under a name Docker gives one, or a container's own end of one (a veth). Its
        addresses do not say: Docker takes networks outside 172.16.0.0/12, and a LAN
        can be inside it."""
        if _DOCKER_BRIDGE.fullmatch(name):
            return True
        return is_containerized and interface_driver(name) == "veth"

    @staticmethod
    def _holds(interfaces: list[dict[str, Any]], address: str) -> bool:
        """Whether an address is in the network of one of the interfaces."""
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in ipaddress.ip_network(iface["cidr"]) for iface in interfaces)

    def _is_containerized(self) -> bool:
        """Detect if running in a container."""
        # Check for .dockerenv file
        if os.path.exists("/.dockerenv"):
            return True
        # Check cgroup for docker/containerd
        try:
            with open("/proc/1/cgroup") as f:
                content = f.read()
                if "docker" in content or "containerd" in content:
                    return True
        except Exception:
            pass
        return False

    async def _get_interfaces_linux(self) -> list[dict[str, Any]]:
        """Get network interfaces using 'ip' command (Linux)."""
        interfaces = []
        subprocess_config = get_subprocess_config({})
        cmd_timeout = 5  # Default timeout for subprocess commands

        # Get interface list
        returncode, stdout, _ = await run_subprocess_safely(
            "ip",
            "-o",
            "-4",
            "addr",
            "show",
            timeout=float(cmd_timeout),
            capture_output=True,
            grace_seconds=subprocess_config["grace_seconds"],
            kill_timeout=subprocess_config["kill_timeout"],
        )

        if returncode != 0:
            raise RuntimeError("ip command failed")

        # Parse output
        # Format: "2: eth0    inet 192.168.1.100/24 brd 192.168.1.255 scope global eth0"
        for line in (stdout or b"").decode().split("\n"):
            if not line.strip():
                continue

            parts = line.split()
            if len(parts) < 4:
                continue

            iface_name = parts[1]
            if "inet" not in parts:
                continue

            inet_idx = parts.index("inet")
            if inet_idx + 1 >= len(parts):
                continue

            ip_cidr = parts[inet_idx + 1]  # "192.168.1.100/24"

            try:
                ip_addr, prefix_len = ip_cidr.split("/")
                network = ipaddress.ip_network(f"{ip_addr}/{prefix_len}", strict=False)

                interfaces.append(
                    {
                        "name": iface_name,
                        "ip": ip_addr,
                        "netmask": str(network.netmask),
                        "cidr": str(network),
                        "prefix_length": int(prefix_len),
                        "is_up": True,
                    }
                )
            except Exception:
                self.logger.warning(
                    "Could not parse interface",
                    extra={"interface_name": iface_name},
                    exc_info=True,
                )
                continue

        return interfaces

    async def _connected_network(
        self, ip: str
    ) -> tuple[str, ipaddress.IPv4Network] | None:
        """The interface whose own network holds ``ip``, and that network, from the
        kernel's route table (/proc/net/route), which carries each netmask."""
        try:
            address = ipaddress.IPv4Address(ip)
            table = await asyncio.to_thread(Path("/proc/net/route").read_text)
        except OSError, ValueError:
            return None
        header, *rows = [line.split() for line in table.splitlines() if line.strip()]
        found: list[tuple[str, ipaddress.IPv4Network]] = []
        for fields in rows:
            row = dict(zip(header, fields, strict=False))
            try:
                destination, gateway, mask = (
                    # Hex, in the host's byte order
                    ipaddress.IPv4Address(struct.pack("=L", int(row[name], 16)))
                    for name in ("Destination", "Gateway", "Mask")
                )
                network = ipaddress.IPv4Network(f"{destination}/{mask}")
            except KeyError, ValueError, struct.error:
                continue
            if network.prefixlen and not int(gateway) and address in network:
                found.append((row["Iface"], network))
        return max(found, key=lambda one: one[1].prefixlen, default=None)

    async def _get_interfaces_fallback(self) -> list[dict[str, Any]]:
        """The host's own address, for a host without the 'ip' command. Its netmask is
        read from the route table; one that is not there is assumed to be a /24, and
        the interface says so (``netmask_assumed``)."""
        interfaces = []

        # Get hostname and resolve it
        try:
            hostname = socket.gethostname()
            local_ip = socket.gethostbyname(hostname)

            connected = await self._connected_network(local_ip)
            name, network = connected or (
                "default",
                ipaddress.IPv4Network(f"{local_ip}/24", strict=False),
            )

            interfaces.append(
                {
                    "name": name,
                    "ip": local_ip,
                    "netmask": str(network.netmask),
                    "cidr": str(network),
                    "prefix_length": network.prefixlen,
                    "netmask_assumed": connected is None,
                    "is_up": True,
                }
            )
        except Exception:
            self.logger.warning("Fallback interface detection failed", exc_info=True)

        return interfaces
