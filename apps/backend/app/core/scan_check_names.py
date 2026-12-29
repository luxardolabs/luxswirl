"""What a network scan makes of an open port: its category, the service it is known by,
and the name and target of the check it would create.

The scan detail panel needs to answer "is this host already fully monitored?",
which means deriving the same names the create-checks path derives. That
derivation lived in three places — the creation service, the categorisation
service, and a 25-line block repeated twice inside a template. It lives here.
"""

from collections.abc import Collection
from typing import Any

from app.shared.tcp_target import join_host_port

# Port → check-type prefix. Kept together so a port added for creation is also a
# port the panel counts as monitored.
PORT_CATEGORIES: dict[str, list[int]] = {
    "web": [80, 443, 8080, 8443, 8000, 3000, 5000, 8006, 8007, 8086, 8123],
    "ssh": [22, 2222],
    "database": [3306, 5432, 5433, 27017, 6379, 1433, 1521],
}

# What answers on a port, where the port says it.
KNOWN_SERVICES: dict[int, str] = {
    53: "DNS",
    1883: "MQTT",
    8006: "Proxmox VE",
    8007: "Proxmox Backup Server",
    8086: "InfluxDB",
    8123: "Home Assistant",
    8883: "MQTT over TLS",
}
DNS_PORT = 53
# What a DNS check made from a scan asks its server for: a name every resolver that
# reaches the internet answers.
DNS_ASKED = "example.com"

_TLS_PORTS = frozenset({443, 8006, 8007, 8443})
# Where a web service says that it is well, when its first page does not.
_HEALTH_PAGES = {8086: "http://{}/health"}

# The category of every port the others do not name: one TCP check each.
OTHER = "other"

# The name prefix each category's checks are created under.
CATEGORY_PREFIX: dict[str, str] = {
    "web": "http",
    "ssh": "ssh",
    "database": "db",
    OTHER: "tcp",
}


def port_category(port: int) -> str:
    """The one category an open port counts in: the web panel, the admin API, MCP and
    the checks made from a scan all read a port through here."""
    for category, ports in PORT_CATEGORIES.items():
        if port in ports:
            return category
    return OTHER


def check_name(prefix: str, host: str, port: int | None = None) -> str:
    """The display name a generated check gets.

    Args:
        prefix: The check-type prefix ("ping", "http", "ssh", "db", "tcp").
        host: Hostname when the scan resolved one, else the IP.
        port: The port, for the per-service checks.

    Returns:
        The name, with dots replaced so it reads as one token.
    """
    suffix = f"_{port}" if port is not None else ""
    return f"{prefix}_{host}{suffix}".replace(".", "_")


def web_url(host: str, port: int) -> str:
    """The URL a web port's HTTP check asks for."""
    first_page = "https://{}" if port in _TLS_PORTS else "http://{}"
    return _HEALTH_PAGES.get(port, first_page).format(join_host_port(host, port))


def services_of(ports: Collection[int]) -> list[dict[str, Any]]:
    """The services these open ports are known by, in port order."""
    return [
        {"port": port, "name": KNOWN_SERVICES[port]}
        for port in sorted(set(ports) & KNOWN_SERVICES.keys())
    ]


def port_check_names(host: str, port: int, address: str | None = None) -> list[str]:
    """The names a check of this port may have from a scan, the one its fitting check
    is made under first. A DNS check asks the host's `address`, and is named for it:
    two servers may share a name. A known service was once a port like any other, so the TCP
    check made of it then still stands for it."""
    prefix = CATEGORY_PREFIX[port_category(port)]
    names = [check_name(prefix, host, port)]
    if port == DNS_PORT:
        names = [check_name("dns", address or host, port)]
    if port in KNOWN_SERVICES:
        names.append(check_name(CATEGORY_PREFIX[OTHER], host, port))
    return list(dict.fromkeys(names))


def is_monitored(host: dict[str, Any], existing: Collection[str]) -> bool:
    """Whether every check a scan would create for a discovered host is among
    `existing`: ping, and one per open port. Never for a host with no address.

    Args:
        host: A discovered host, with `ip`, optional `hostname` and `open_ports`.
        existing: The names of the agent's checks.
    """
    target = host.get("hostname") or host["ip"]
    if not target:
        return False
    return check_name("ping", target) in existing and all(
        any(name in existing for name in port_check_names(target, port, host["ip"]))
        for port in host.get("open_ports") or []
    )
