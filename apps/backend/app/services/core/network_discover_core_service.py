"""
Network discovery job enrichment service.

Handles server-side business logic for network_discover jobs:
- Inferring networks from discovered gateways
- Generating scan suggestions
- Adding helpful warnings and recommendations
"""

import ipaddress
from typing import Any

from app.core.job_result import read_result
from app.models.enum_model import JobType
from app.shared.jobs.network_discover import suggest_scan
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.jobs.network_discover")

# A suggested scan, whether it is a guess, and what to know about it.
_SUGGESTION_KEYS = ("suggested_scan", "suggested_scan_guessed", "suggested_scan_note")


class NetworkDiscoverCoreService:
    """Server-side service for network_discover job results."""

    @staticmethod
    def result_counts(result: dict[str, Any]) -> dict[str, Any]:
        """A discovery in short: how many interfaces, and the network it suggests."""
        result = read_result(JobType.NETWORK_DISCOVER, result)
        return {
            "interfaces_found": len(result.get("interfaces", [])),
            "suggested_scan": result.get("suggested_scan"),
            "suggested_scan_guessed": result.get("suggested_scan_guessed"),
        }

    @staticmethod
    def enrich_result(result: dict[str, Any]) -> dict[str, Any]:
        """
        Enrich network_discover job results with intelligent inference.

        Takes raw data from agent (gateways, interfaces, ARP neighbors) and adds:
        - inferred_network: Best guess at the network to scan
        - suggested_scan: Recommended scan target
        - suggested_scan_guessed: Whether its size is a guess, the netmask unseen
        - suggested_scan_note: What to know about it, or None
        - warnings: Helpful messages about containerization, recommendations

        Args:
            result: Raw result from network_discover job

        Returns:
            Enriched result dictionary with suggestions and warnings
        """
        result = read_result(JobType.NETWORK_DISCOVER, result)
        enriched = result.copy()

        # Get gateway information from raw agent data
        real_gateway = result.get("real_gateway")
        default_gateway = result.get("default_gateway")
        is_containerized = result.get("is_containerized", False)
        interfaces = result.get("interfaces", [])

        # Populate gateway field on interfaces where gateway is in the same network
        if default_gateway and interfaces:
            try:
                gateway_ip = ipaddress.ip_address(default_gateway)
                for iface in interfaces:
                    cidr = iface.get("cidr")
                    if cidr:
                        try:
                            network = ipaddress.ip_network(cidr, strict=False)
                            if gateway_ip in network:
                                iface["gateway"] = default_gateway
                                logger.debug(
                                    "Added gateway to interface",
                                    extra={
                                        "default_gateway": default_gateway,
                                        "interface_name": iface.get("name"),
                                        "cidr": cidr,
                                    },
                                )
                        # swallowed-exceptions: per-interface enrichment — an
                        # interface we cannot read still leaves the others usable.
                        except Exception:
                            logger.debug(
                                "Error checking gateway for interface",
                                extra={"interface_name": iface.get("name")},
                                exc_info=True,
                            )
            except Exception:
                logger.warning(
                    "Could not match the default gateway to an interface; "
                    "interfaces are left without a gateway",
                    extra={"default_gateway": default_gateway},
                    exc_info=True,
                )

        for iface in interfaces:
            NetworkDiscoverCoreService._suggest_for_interface(iface)

        # Strategy 1: a gateway found beyond Docker. Its network is an interface's when
        # the agent has one there (and so its netmask), else a guess.
        if real_gateway:
            known = NetworkDiscoverCoreService._interface_of(real_gateway, interfaces)
            suggestion = (
                {key: known[key] for key in _SUGGESTION_KEYS}
                if known
                else NetworkDiscoverCoreService._guess_from_gateway(real_gateway)
            )
            if suggestion:
                enriched.update(suggestion)
                inferred_network = suggestion["suggested_scan"]
                enriched["inferred_network"] = inferred_network
                logger.info(
                    "Inferred network from gateway",
                    extra={
                        "inferred_network": inferred_network,
                        "real_gateway": real_gateway,
                        "guessed": suggestion["suggested_scan_guessed"],
                    },
                )
                enriched["warning"] = (
                    f"Agent is running in container mode. "
                    f"Discovered real gateway {real_gateway} via TTL tracing. "
                    f"Suggested network: {inferred_network}"
                    f"{' (a guess)' if suggestion['suggested_scan_guessed'] else ''}. "
                    f"For full interface visibility, consider using 'network_mode: host'."
                )

        # Strategy 2: Use interface suggested scans (if running in host mode)
        elif interfaces:
            # Use the first interface's suggested scan (sorted by priority)
            first_iface = interfaces[0]
            if "suggested_scan" in first_iface:
                enriched.update({key: first_iface.get(key) for key in _SUGGESTION_KEYS})
                enriched["inferred_network"] = first_iface["suggested_scan"]
                logger.info(
                    "Using interface suggested scan",
                    extra={"suggested_scan": first_iface["suggested_scan"]},
                )

        # Strategy 3: No useful data - suggest host mode
        elif is_containerized and not real_gateway:
            enriched["warning"] = (
                "Agent is running in container mode without real gateway discovery. "
                "Consider using 'network_mode: host' for better network discovery."
            )

        return enriched

    @staticmethod
    def _suggest_for_interface(iface: dict[str, Any]) -> None:
        """Hold the scan the agent suggests for an interface to the netmask it reports,
        and say whether it is a guess: an older agent suggests the /24 it is in
        whatever the netmask, and names the interface `default` when it assumed one."""
        if "suggested_scan" not in iface:
            return
        assumed = iface.get("netmask_assumed", iface.get("name") == "default")
        try:
            iface.update(
                suggest_scan(
                    str(iface.get("ip")),
                    str(iface.get("cidr")),
                    netmask_known=not assumed,
                )
            )
        except ValueError:
            logger.debug(
                "Kept the agent's own suggestion for an interface",
                extra={"interface_name": iface.get("name")},
            )

    @staticmethod
    def _interface_of(
        gateway: object, interfaces: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """The interface whose network holds `gateway`, once it has a suggestion."""
        for iface in interfaces:
            try:
                network = ipaddress.ip_network(str(iface.get("cidr")), strict=False)
                holds = ipaddress.ip_address(str(gateway)) in network
            except ValueError:  # swallowed-exceptions: an interface with no network of its own holds no gateway; it stays in the result as reported
                continue
            if holds and all(key in iface for key in _SUGGESTION_KEYS):
                return iface
        return None

    @staticmethod
    def _guess_from_gateway(gateway: object) -> dict[str, Any] | None:
        """The /24 around a gateway whose network's size the agent cannot see."""
        try:
            network = ipaddress.IPv4Network(f"{gateway}/24", strict=False)
        except ValueError:
            return None
        return {
            "suggested_scan": str(network),
            "suggested_scan_guessed": True,
            "suggested_scan_note": (
                "A guess: the agent is in a container and sees only the container's "
                f"network. It found the gateway {gateway} but cannot see its network's "
                "size, so a /24 is assumed. Check the network's real netmask before you "
                "scan it, or run the agent on the host's network to have it read."
            ),
        }
