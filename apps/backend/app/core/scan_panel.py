"""Display shaping for a network-scan job's detail panel.

The panel used to derive all of this in Jinja — sorting hosts, deriving the
check names a scan would create to decide whether a host is already monitored
(a 25-line block repeated twice), splitting chunks by whether they found
anything, and the response-rate percentages.
"""

from typing import Any

from app.core.scan_check_names import (
    DNS_ASKED,
    DNS_PORT,
    KNOWN_SERVICES,
    OTHER,
    PORT_CATEGORIES,
    check_name,
    is_monitored,
    port_category,
    port_check_names,
    services_of,
    web_url,
)
from app.shared.tcp_target import join_host_port

# Every key the job panels read off a result. The agent sends some of them only
# sometimes (`chunks_scanned` only when it chunked, `real_gateway` only behind a
# container), and the templates raise on a key that is absent.
_DISCOVER_PANEL_KEYS = (
    "arp_neighbors",
    "default_gateway",
    "docker_gateway",
    "hostname",
    "inferred_network",
    "is_containerized",
    "network_size",
    "real_gateway",
    "recommendations",
    "suggested_scan_guessed",
    "suggested_scan_note",
    "warning",
)
_SCAN_PANEL_KEYS = (
    "chunk_metrics",
    "chunks_scanned",
    "discovered_hosts",
    "hosts_not_tried",
    "hosts_responding",
    "hosts_scanned",
    "hosts_with_ports_not_tried",
    "scan_duration_seconds",
    "summary",
)
# The figures the panel formats and does arithmetic on, of a chunk.
_CHUNK_FIGURES = ("duration_seconds", "hosts_found", "hosts_scanned")
# A scan's categories, of which it reports only those its ports asked about.
_SCAN_CATEGORIES = (*PORT_CATEGORIES, OTHER)


def panel_result(job_type: str, result: dict[str, Any] | None) -> dict[str, Any]:
    """`result`, as `read_result` gives it, with every key its job type's panel reads,
    None where it has none."""
    result = result or {}
    if job_type == "network_discover":
        return {**dict.fromkeys(_DISCOVER_PANEL_KEYS), **result}
    if job_type == "network_scan":
        categorized = result.get("categorized_hosts") or {}
        return {
            **dict.fromkeys(_SCAN_PANEL_KEYS),
            **result,
            "categorized_hosts": {
                **{category: [] for category in _SCAN_CATEGORIES},
                **categorized,
            },
        }
    return result


def _pct(part: float, whole: float) -> float | None:
    """`part` as a percentage of `whole`, or None when there is no whole."""
    if not whole:
        return None
    return round(part / whole * 100, 1)


# The button title for each category's quick-create check.
_QUICK_TITLES = {
    "web": "Create HTTP check for port {port}",
    "ssh": "Create TCP check for SSH port {port}",
    "database": "Create TCP check for database port {port}",
    OTHER: "Create TCP check for port {port}",
}


def _port_check(host: dict[str, Any], target: str, port: int) -> dict[str, str]:
    """The fitting check of a host's open port, as a button posts it."""
    names = port_check_names(target, port, host.get("ip"))
    if port == DNS_PORT and host.get("ip"):
        return {
            "check_type": "dns",
            "target": DNS_ASKED,
            "nameserver": host["ip"],
            "display_name": names[0],
        }
    if port_category(port) == "web":
        return {
            "check_type": "http",
            "target": web_url(target, port),
            "display_name": names[0],
        }
    # A DNS check asks an address, so a host with none gets the TCP one, named last.
    return {
        "check_type": "tcp",
        "target": join_host_port(target, port),
        "display_name": names[-1],
    }


def _port_title(kind: str, port: int, check_type: str) -> str:
    service = KNOWN_SERVICES.get(port)
    if service is None:
        return _QUICK_TITLES[kind].format(port=port)
    return f"Create {check_type.upper()} check for {service} (port {port})"


def quick_checks(
    host: dict[str, Any], existing_checks: set[str]
) -> list[dict[str, Any]]:
    """The quick-create buttons one discovered host shows, in the panel's order:
    one per open port (in the order the scan found them), then ping.

    Each carries its category (`kind`), port, the check's name and whether the
    agent already has it, the button's title, and the values it posts.
    """
    target = host.get("hostname") or host["ip"]
    if not target:
        return []  # the scan gave no address to check
    buttons: list[dict[str, Any]] = []
    for port in host.get("open_ports") or []:
        kind = port_category(port)
        vals = _port_check(host, target, port)
        buttons.append(
            {
                "kind": kind,
                "port": port,
                "service": KNOWN_SERVICES.get(port),
                "exists": not existing_checks.isdisjoint(
                    port_check_names(target, port, host.get("ip"))
                ),
                "title": _port_title(kind, port, vals["check_type"]),
                # The older names too: the button may be pressed for another agent, or
                # from a panel drawn before that check was made.
                "vals": {
                    **vals,
                    "port": str(port),
                    "names": ",".join(port_check_names(target, port, host.get("ip"))),
                },
            }
        )
    ping = check_name("ping", target)
    buttons.append(
        {
            "kind": "ping",
            "port": None,
            "service": None,
            "exists": ping in existing_checks,
            "title": "Create ping check",
            "vals": {"check_type": "ping", "target": target, "display_name": ping},
        }
    )
    return buttons


def build_scan_view(
    result: dict[str, Any] | None, existing_checks: set[str]
) -> dict[str, Any]:
    """Shape an enriched network-scan result for the detail panel.

    Args:
        result: The enriched scan result (`NetworkScanCoreService.enrich_result`),
            or None for a job with no result yet.
        existing_checks: Display names of the agent's current checks.

    Returns:
        hosts sorted by IP, each carrying `all_checks_exist`; the new/monitored
        counts the filter pills show; the chunk split; and the response rate.
    """
    if not result:
        return {
            "scan_hosts": [],
            "scan_new_count": 0,
            "scan_monitored_count": 0,
            "scan_response_pct": None,
            "scan_chunks_with_findings": [],
            "scan_chunks_without_findings": [],
        }

    hosts = sorted(
        result.get("discovered_hosts") or [], key=lambda h: str(h.get("ip") or "")
    )
    for host in hosts:
        host["all_checks_exist"] = is_monitored(host, existing_checks)
        host["quick_checks"] = quick_checks(host, existing_checks)
        host["known_as"] = ", ".join(
            service["name"] for service in services_of(host.get("open_ports") or [])
        )

    monitored = sum(1 for host in hosts if host["all_checks_exist"])

    chunks = [
        {"subnet": None, **dict.fromkeys(_CHUNK_FIGURES, 0), **chunk}
        for chunk in result.get("chunk_metrics") or []
    ]
    for chunk in chunks:
        chunk["found_pct"] = _pct(chunk["hosts_found"], chunk["hosts_scanned"])

    return {
        "scan_hosts": hosts,
        "scan_new_count": len(hosts) - monitored,
        "scan_monitored_count": monitored,
        "scan_response_pct": _pct(
            result.get("hosts_responding") or 0, result.get("hosts_scanned") or 0
        ),
        "scan_chunks_with_findings": [c for c in chunks if c["hosts_found"] > 0],
        "scan_chunks_without_findings": [c for c in chunks if c["hosts_found"] <= 0],
    }
