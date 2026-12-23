"""
Network scan job enrichment service.

Handles server-side business logic for network_scan jobs:
- Categorizing discovered hosts
- Generating summary statistics
- Identifying interesting devices
- Creating follow-up recommendations
"""

import ipaddress
import re
from typing import Any

from app.core.scan_check_names import OTHER, PORT_CATEGORIES, port_category
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.jobs.network_scan")


# One DNS label: letters, digits, hyphens and (as reverse DNS on Windows
# networks returns them) underscores, 1-63 long, never starting or ending with
# a hyphen. Nothing a URL reads as userinfo, port, path or query can pass.
_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
_MAX_HOSTNAME = 253
_PORT_RANGES = re.compile(
    r"[0-9]{1,5}(?:-[0-9]{1,5})?(?:, [0-9]{1,5}(?:-[0-9]{1,5})?)*"
)

# The keys `enrich_result` derives. An agent's result that names one is never
# read: the server builds each from the hosts `scan_hosts` validated.
_DERIVED_KEYS = frozenset(
    {
        "summary",
        "host_categories",
        "recommendations",
        "hosts_by_category",
        "categorized_hosts",
        "port_aware_summary",
        "port_aware_recommendations",
    }
)


def _ip(value: object) -> str | None:
    """`value` if it is an IP address, as Python writes it; nothing otherwise."""
    if not isinstance(value, str):
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _hostname(value: object) -> str | None:
    """`value` if it is a DNS hostname; nothing otherwise."""
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_HOSTNAME:
        return None
    if all(_LABEL.fullmatch(label) for label in value.split(".")):
        return value
    return None


def _port_numbers(value: object) -> list[int]:
    """The port numbers in `value`, if it is a list; nothing otherwise."""
    if not isinstance(value, list):
        return []
    return [
        p
        for p in value
        if isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535
    ]


def _not_tried(value: object) -> str | None:
    """`value` if it names ports in words, as `22, 8000-8100`; nothing otherwise."""
    return value if isinstance(value, str) and _PORT_RANGES.fullmatch(value) else None


def _figure(value: object) -> int:
    """`value` if it is a count; 0 otherwise, as for a scan that sent none."""
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else 0
    )


def _categorize(hosts: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The hosts of each category. A host is in every category one of its open ports is
    in (`port_category`), so the counts can add up to more than the hosts."""
    categorized: dict[str, list[dict[str, Any]]] = {
        category: [] for category in (*PORT_CATEGORIES, OTHER)
    }
    for host in hosts:
        for category in dict.fromkeys(map(port_category, host["open_ports"])):
            categorized[category].append(host)
    return categorized


class NetworkScanCoreService:
    """Server-side service for network_scan job results."""

    @staticmethod
    def scan_hosts(result: dict[str, Any]) -> list[dict[str, Any]]:
        """The scan's hosts, each a mapping whose `ip` is an IP address or
        None, `hostname` a DNS hostname or None, `open_ports` port numbers, and
        `ports_not_tried`, where it has one, ports in words or None.

        The agent writes the result, and a check made from a host connects to
        its hostname, else its ip: an entry that is not a mapping is dropped,
        an `ip` or `hostname` that is not one is None (a hostname such as
        "10.1.2.3@10.9.9.9" would make a URL that connects to another host),
        and a port that is not a number is left out.
        """
        hosts = result.get("discovered_hosts")
        if not isinstance(hosts, list):
            return []
        return [
            {
                **host,
                "ip": _ip(host.get("ip")),
                "hostname": _hostname(host.get("hostname")),
                "open_ports": _port_numbers(host.get("open_ports")),
                **(
                    {"ports_not_tried": _not_tried(host["ports_not_tried"])}
                    if "ports_not_tried" in host
                    else {}
                ),
            }
            for host in hosts
            if isinstance(host, dict)
        ]

    @staticmethod
    def category_counts(hosts: list[dict[str, Any]]) -> dict[str, int]:
        """How many of `hosts` are in each category, and how many have no open port."""
        return {
            **{category: len(found) for category, found in _categorize(hosts).items()},
            "no_open_ports": sum(1 for host in hosts if not host["open_ports"]),
        }

    @staticmethod
    def not_tried_counts(
        result: dict[str, Any], hosts: list[dict[str, Any]]
    ) -> dict[str, int]:
        """What a scan that ran out of time did not look at: addresses never asked,
        and found hosts some of whose ports were never tried."""
        return {
            "hosts_not_tried": _figure(result.get("hosts_not_tried")),
            "hosts_with_ports_not_tried": sum(
                1 for host in hosts if host.get("ports_not_tried")
            ),
        }

    @staticmethod
    def result_counts(result: dict[str, Any]) -> dict[str, Any]:
        """A scan's result in figures alone: the addresses scanned, the hosts found,
        how many of each there was no time to look at whole, and how many are in each
        category."""
        hosts = NetworkScanCoreService.scan_hosts(result)
        return {
            "hosts_scanned": result.get("hosts_scanned"),
            "hosts_found": len(hosts),
            **NetworkScanCoreService.not_tried_counts(result, hosts),
            **NetworkScanCoreService.category_counts(hosts),
        }

    @staticmethod
    def one_listing(result: dict[str, Any]) -> dict[str, Any]:
        """A scan's result with its hosts listed once, each naming its categories: what
        `enrich_result` groups them by, without the copies."""
        hosts = NetworkScanCoreService.scan_hosts(result)
        return {
            **{k: v for k, v in result.items() if k not in _DERIVED_KEYS},
            **NetworkScanCoreService.not_tried_counts(result, hosts),
            "category_counts": NetworkScanCoreService.category_counts(hosts),
            "discovered_hosts": [
                {
                    **host,
                    "categories": list(
                        dict.fromkeys(map(port_category, host["open_ports"]))
                    ),
                }
                for host in hosts
            ],
        }

    @staticmethod
    def enrich_result(result: dict[str, Any]) -> dict[str, Any]:
        """
        Enrich network_scan job results with analysis and recommendations.

        Takes raw scan data from the agent (discovered hosts, ports, etc.) and adds
        what the web panel and the admin API read. Every listing and count comes from
        one grouping (`_categorize`), so they agree:
        - categorized_hosts, hosts_by_category: the hosts of each category
        - host_categories: how many hosts are in each
        - summary, port_aware_summary: the counts in words
        - recommendations, port_aware_recommendations: suggested next steps

        Args:
            result: Raw result from network_scan job

        Returns:
            Enriched result with analysis and recommendations

        The agent writes the result: every key derived here (`_DERIVED_KEYS`) is the
        server's own, built from the validated hosts, never the agent's copy.
        """
        enriched = {k: v for k, v in result.items() if k not in _DERIVED_KEYS}
        hosts = NetworkScanCoreService.scan_hosts(result)
        enriched["discovered_hosts"] = hosts
        enriched |= NetworkScanCoreService.not_tried_counts(result, hosts)

        found = _categorize(hosts)
        web, ssh, database, other = (
            found[category] for category in ("web", "ssh", "database", OTHER)
        )

        # A category none of whose ports the scan asked about, and which no host is
        # in, is left out.
        scan_params = result.get("scan_params")
        scanned = {
            port_category(port)
            for port in _port_numbers(
                scan_params.get("ports") if isinstance(scan_params, dict) else None
            )
        }
        enriched["categorized_hosts"] = {
            category: members
            for category, members in found.items()
            if members or category in scanned or category == OTHER
        }
        enriched["hosts_by_category"] = {
            "web_servers": web,
            "ssh_servers": ssh,
            "database_servers": database,
            "other_hosts": other,
        }

        if not hosts:
            enriched["summary"] = "No hosts discovered on network"
            enriched["port_aware_summary"] = (
                "Discovered 0 host(s) — none in scanned categories"
            )
            enriched["port_aware_recommendations"] = []
            return enriched

        enriched["host_categories"] = {
            "web_servers": len(web),
            "ssh_servers": len(ssh),
            "database_servers": len(database),
            "other_services": len(other),
            "no_open_ports": sum(1 for host in hosts if not host["open_ports"]),
        }
        enriched["summary"] = (
            f"Discovered {len(hosts)} host(s): "
            f"{len(web)} web, "
            f"{len(ssh)} SSH, "
            f"{len(database)} database, "
            f"{len(other)} other services"
        )
        in_words = ", ".join(
            f"{len(members)} {category}"
            for category, members in found.items()
            if members
        )
        enriched["port_aware_summary"] = (
            f"Discovered {len(hosts)} host(s): {in_words}"
            if in_words
            else f"Discovered {len(hosts)} host(s) — none in scanned categories"
        )

        checks_to_make = []
        if web:
            checks_to_make.append(
                f"Create HTTP checks for {len(web)} web server(s) discovered"
            )
        if ssh:
            checks_to_make.append(
                f"Create TCP checks for {len(ssh)} SSH server(s) discovered"
            )
        recommendations = list(checks_to_make)
        port_aware = list(checks_to_make)
        if database:
            recommendations.append(
                f"Review {len(database)} database server(s) - ensure they're not publicly exposed"
            )
            port_aware.append(
                f"Consider creating database health checks for {len(database)} database server(s)"
            )
        if recommendations:
            enriched["recommendations"] = recommendations
        enriched["port_aware_recommendations"] = port_aware

        logger.info(
            "Enriched network_scan",
            extra={
                "total_hosts": len(hosts),
                "web_count": len(web),
                "ssh_count": len(ssh),
                "db_count": len(database),
            },
        )
        return enriched
