"""What a job's result holds, read off what its agent sent.

The agent writes the result, so nothing in it is taken as it comes: each key the
server or a page reads has one kind of value (`_SCAN`, `_DISCOVER`), and a value of
another kind is left out, as if the agent had not sent the key. A key no table names
is kept as it is and read by nobody. Everything that reads a result reads it through
`read_result`, as it arrives and as it is stored.
"""

import ipaddress
import re
from collections.abc import Callable, Mapping
from typing import Any

# The largest figure a result can hold: past any count or duration, and small enough
# to format and divide.
MAX_FIGURE = 10**15

# One DNS label: letters, digits, hyphens and (as reverse DNS on Windows
# networks returns them) underscores, 1-63 long, never starting or ending with
# a hyphen. Nothing a URL reads as userinfo, port, path or query can pass.
_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
_MAX_HOSTNAME = 253
# A number as a resolver reads one in an IPv4 address: decimal, octal or hexadecimal.
_NUMBER = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")
# A label no name of another machine has: what the hosts file of a system, or of a
# container, calls the machine it is on (`ip6-localhost`, `localhost6`), or everybody.
_READER_ITSELF = re.compile(
    r"(?:ip6-)?(?:localhost|loopback)[46]?"
    r"|ip6-(?:localnet|mcastprefix|allnodes|allrouters|allhosts)"
)
# An IPv6 zone: an interface's name or number. `ipaddress` takes any text for one.
_ZONE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PORT_RANGES = re.compile(
    r"[0-9]{1,5}(?:-[0-9]{1,5})?(?:, [0-9]{1,5}(?:-[0-9]{1,5})?)*"
)

# A reader gives the value when it is of its kind, else None.
_Reader = Callable[[object], object]


def figure(value: object) -> int | float | None:
    """`value` if it is a count or a duration."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    return value if 0 <= value <= MAX_FIGURE else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _texts(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str)]


def _mapping(value: object) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _read(value: Mapping[str, Any], readers: Mapping[str, _Reader]) -> dict[str, Any]:
    """`value` with each key `readers` names read by its reader, and left out where
    that reads nothing."""
    read = {
        key: readers[key](item) if key in readers else item
        for key, item in value.items()
    }
    return {k: v for k, v in read.items() if v is not None or k not in readers}


def _rows(readers: Mapping[str, _Reader]) -> _Reader:
    """A reader of a list of mappings, each read by `readers`."""

    def read(value: object) -> list[dict[str, Any]] | None:
        if not isinstance(value, list):
            return None
        return [_read(item, readers) for item in value if isinstance(item, dict)]

    return read


def _ip(value: object) -> str | None:
    """`value` if it is an IP address, as Python writes it."""
    if not isinstance(value, str):
        return None
    _, has_zone, zone = value.partition("%")
    if has_zone and not _ZONE.fullmatch(zone):
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _hostname(value: object) -> str | None:
    """`value` if it is a DNS hostname that names another machine than its reader.

    Whoever holds an address writes its reverse name. One in any form of an address
    (`10.0.0.7`, `10.7`, `167772167`, `0x0a.0.0.7`: a resolver takes a name whose last
    label is a number for one) would send a check to that address, and `localhost`, by
    any of its names, to the agent itself: neither is a name."""
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_HOSTNAME:
        return None
    labels = value.split(".")
    if not all(_LABEL.fullmatch(label) for label in labels):
        return None
    if _NUMBER.fullmatch(labels[-1]):
        return None
    lowered = [label.lower() for label in labels]
    if any(map(_READER_ITSELF.fullmatch, lowered)):
        return None
    # The machine a container runs on, as Docker names it inside.
    if lowered[-2:] == ["docker", "internal"]:
        return None
    return value


def port_numbers(value: object) -> list[int]:
    """The port numbers in `value`, if it is a list; nothing otherwise."""
    if not isinstance(value, list):
        return []
    return [
        p
        for p in value
        if isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535
    ]


def _not_tried(value: object) -> str | None:
    """`value` if it names ports in words, as `22, 8000-8100`."""
    return value if isinstance(value, str) and _PORT_RANGES.fullmatch(value) else None


def scan_hosts(value: object) -> list[dict[str, Any]]:
    """A scan's hosts, each a mapping whose `ip` is an IP address or None, `hostname`
    a DNS hostname or None, `open_ports` port numbers, and `ports_not_tried`, where it
    has one, ports in words or None.

    A check made from a host connects to its hostname, else its ip: an entry that is
    not a mapping is dropped, an `ip` or `hostname` that is not one is None (a hostname
    such as "10.1.2.3@10.9.9.9" would make a URL that connects to another host, as one
    that reads as an address would), and a
    port that is not a number is left out.
    """
    if not isinstance(value, list):
        return []
    return [
        {
            **host,
            "ip": _ip(host.get("ip")),
            "hostname": _hostname(host.get("hostname")),
            "open_ports": port_numbers(host.get("open_ports")),
            **(
                {"ports_not_tried": _not_tried(host["ports_not_tried"])}
                if "ports_not_tried" in host
                else {}
            ),
        }
        for host in value
        if isinstance(host, dict)
    ]


# A scan the server or the agent suggests, on a discovery and on each interface.
_SUGGESTION: dict[str, _Reader] = {
    "suggested_scan": _text,
    "suggested_scan_guessed": _flag,
    "suggested_scan_note": _text,
}

_SCAN: dict[str, _Reader] = {
    "chunk_metrics": _rows(
        {
            "subnet": _text,
            "duration_seconds": figure,
            "hosts_found": figure,
            "hosts_scanned": figure,
        }
    ),
    "chunks_scanned": figure,
    "discovered_hosts": scan_hosts,
    "hosts_not_tried": figure,
    "hosts_responding": figure,
    "hosts_scanned": figure,
    "hosts_with_ports_not_tried": figure,
    "scan_duration_seconds": figure,
    "scan_params": _mapping,
    "subnet": _text,
}

_DISCOVER: dict[str, _Reader] = {
    **_SUGGESTION,
    "arp_neighbors": _texts,
    "default_gateway": _text,
    "docker_gateway": _text,
    "duration_seconds": figure,
    "hostname": _text,
    "inferred_network": _text,
    "interfaces": _rows(
        {
            **_SUGGESTION,
            "cidr": _text,
            "gateway": _text,
            "ip": _text,
            "is_up": _flag,
            "name": _text,
            "netmask": _text,
            "netmask_assumed": _flag,
            "prefix_length": figure,
        }
    ),
    "is_containerized": _flag,
    "network_size": figure,
    "real_gateway": _text,
    "recommendations": _texts,
    "total_interfaces": figure,
    "warning": _text,
}

# By `JobType`, a str: the models read a result through here too, so none is imported.
_READERS: dict[str, dict[str, _Reader]] = {
    "network_scan": _SCAN,
    "network_discover": _DISCOVER,
}


def read_result(job_type: str, result: Mapping[str, Any]) -> dict[str, Any]:
    """`result` holding only what a `job_type` job's result should, under the keys
    anything reads. Fresh lists and mappings: `result` is left as it was."""
    return _read(result, _READERS.get(job_type, {}))
