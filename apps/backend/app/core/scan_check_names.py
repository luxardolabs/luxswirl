"""The check names a network scan would create, and the ports that drive them.

The scan detail panel needs to answer "is this host already fully monitored?",
which means deriving the same names the create-checks path derives. That
derivation lived in three places — the creation service, the categorisation
service, and a 25-line block repeated twice inside a template. It lives here.
"""

from typing import Any

from app.shared.tcp_target import join_host_port

# Port → check-type prefix. Kept together so a port added for creation is also a
# port the panel counts as monitored.
PORT_CATEGORIES: dict[str, list[int]] = {
    "web": [80, 443, 8080, 8443, 8000, 3000, 5000],
    "ssh": [22, 2222],
    "database": [3306, 5432, 5433, 27017, 6379, 1433, 1521],
}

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
    scheme = "https" if port in (443, 8443) else "http"
    return f"{scheme}://{join_host_port(host, port)}"


def expected_check_names(host: dict[str, Any]) -> list[str]:
    """Every check name a scan would create for one discovered host.

    Args:
        host: A discovered host, with `ip`, optional `hostname` and `open_ports`.

    Returns:
        The ping check plus one per open port; none for a host with no address.
    """
    target = host.get("hostname") or host["ip"]
    if not target:
        return []
    return [
        check_name("ping", target),
        *(
            check_name(CATEGORY_PREFIX[port_category(port)], target, port)
            for port in host.get("open_ports") or []
        ),
    ]
