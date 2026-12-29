"""Which machine and port a check reaches, as far as its own settings say.

Read from text alone: the server looks no name up, since what a name leads to is the
agent's to know (its DNS is another). So an address and a name are never taken for one
machine here; whoever knows that they are (a scan names the address and the name of each
host it found) says so (`HostNames`).

The host is read through `target_origin`, which shows none it cannot read with certainty.
"""

import ipaddress
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from typing import Any, NamedTuple, Protocol
from urllib.parse import urlsplit

from app.core.target_origin import target_origin
from app.models.enum_model import CheckType
from app.shared.request_settings import ConnectTo
from app.shared.tcp_target import split_stored

_DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
    "mysql": 3306,
    "mariadb": 3306,
    "postgres": 5432,
    "postgresql": 5432,
}
_DNS_PORT = 53


class Reach(NamedTuple):
    """Where a check connects: a host as `one_host` writes it, and the port, None for a
    ping or a port the settings do not say."""

    host: str
    port: int | None


class _Settings(Protocol):
    @property
    def check_type(self) -> str: ...
    @property
    def target(self) -> str: ...
    @property
    def connect_to(self) -> str | None: ...
    @property
    def nameserver(self) -> str | None: ...
    @property
    def connection_string(self) -> str | None: ...
    @property
    def port(self) -> int | None: ...


def one_host(text: str | None) -> str | None:
    """`text` as every spelling of one address or name is written here: an IPv6 address
    without brackets or zone, one that carries an IPv4 address as that, a name in lower
    case without its final dot. None for nothing, several hosts, or one not read."""
    host = (text or "").strip().strip("[]").partition("%")[0].rstrip(".").lower()
    if not host or not {"*", ","}.isdisjoint(host):
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def is_address(host: str) -> bool:
    """Whether `host` is an IP address, and no name."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def reach_of(check: _Settings) -> Reach | None:
    """Where `check` connects, or None when its settings do not say: a heartbeat, a DNS
    check that asks its agent's own server, a database address with several hosts."""
    match check.check_type:
        case CheckType.HEARTBEAT:
            return None
        case CheckType.TCP:
            try:
                name, port = split_stored(check.target)
            except ValueError:
                return None
            return _reach(name, port)
        case CheckType.DNS:
            return (
                _reach(check.nameserver, check.port or _DNS_PORT)
                if check.nameserver
                else None
            )
        case CheckType.HTTP | CheckType.JSON if check.connect_to:
            try:
                dialled = ConnectTo.parse(check.connect_to)
            except ValueError:
                return None
            return _reach(dialled.host, dialled.port)
        case CheckType.MYSQL | CheckType.POSTGRES:
            return _of_url(check.connection_string or check.target)
        case _:
            return _of_url(check.target)


def _reach(host: str | None, port: int | None) -> Reach | None:
    read = one_host(host)
    return Reach(read, port) if read else None


def _of_url(target: str) -> Reach | None:
    """The host and port of a URL, a `key=value` connection string or a bare host."""
    shown = target_origin(target)
    if shown.startswith("host="):
        parts = dict(part.partition("=")[::2] for part in shown.split())
        port = parts.get("port", "")
        return _reach(parts["host"], int(port) if port.isdigit() else 5432)
    try:
        url = urlsplit(shown if "://" in shown else f"//{shown}")
        scheme = url.scheme.partition("+")[0]
        return _reach(url.hostname, url.port or _DEFAULT_PORTS.get(scheme))
    except ValueError:
        return None


class HostNames:
    """The addresses and names a scan found to be one machine. A name the scan gave to
    several addresses (one generic reverse record for many) says nothing, and is left
    out."""

    def __init__(self, hosts: Iterable[Mapping[str, Any]]) -> None:
        pairs = {
            (address, name)
            for host in hosts
            if (address := one_host(host.get("ip")))
            and (name := one_host(host.get("hostname")))
        }
        addresses = Counter(name for _, name in pairs)
        self.shared = frozenset(name for name, n in addresses.items() if n > 1)
        self._address = {
            name: address for address, name in pairs if name not in self.shared
        }

    def machine(self, host: str) -> str:
        """The address of the machine `host` names, or `host` itself."""
        return self._address.get(host, host)


def alike(host: str, names: Collection[str]) -> bool:
    """Whether `host`, a name, could be one of `names` written shorter or longer
    (`nas` and `nas.example.com`): the same first label, and one the start of the other."""
    if is_address(host):
        return False
    return any(
        name != host
        and not is_address(name)
        and (name.startswith(f"{host}.") or host.startswith(f"{name}."))
        for name in names
    )
