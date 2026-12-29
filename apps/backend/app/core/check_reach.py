"""Which machine and port a check reaches, as far as its own settings say.

Read from text alone: the server looks no name up, since what a name leads to is the
agent's to know (its DNS is another). So an address and a name are never taken for one
machine here; whoever knows that they are (a scan names the address and the name of each
host it found) says so (`HostNames`).

The host is what the check's own page shows a viewer (`target_origin`) and never more: an
address or a name, so nothing else a stored target holds comes out as one.
"""

import ipaddress
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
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
    case without its final dot. None for anything else: nothing, several hosts, a URL,
    or text a check's page would not show whole to a viewer (`target_origin`)."""
    host = (text or "").strip().rstrip(".").lower()
    if (address := _address(host)) is not None:
        return address
    # A colon is a port's or a scheme's: the text is more than a host.
    # What the page hides it shows as `***`.
    whole = {":", "*"}.isdisjoint(host) and target_origin(host) == host
    return host if host and whole else None


def _address(host: str) -> str | None:
    """`host` as an IP address, or None when it is none."""
    bare, zoned, _ = host.strip("[]").partition("%")
    try:
        address = ipaddress.ip_address(bare)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv4Address):
        return None if zoned else str(address)
    return str(address.ipv4_mapped or address)


def is_address(host: str) -> bool:
    """Whether `host` is an IP address, and no name."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def reach_of(check: _Settings) -> Reach | None:
    """Where `check` connects, or None when its settings do not say: a heartbeat, a DNS
    check that names no server's address, a database address with several hosts."""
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
            # An address alone is asked: a run with any other nameserver ends at once.
            server = _address((check.nameserver or "").strip())
            return Reach(server, check.port or _DNS_PORT) if server else None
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
    # An IPv6 address is known without its zone, which `target_origin` shows none of.
    if address := _address(target.strip()):
        return Reach(address, None)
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
    """The addresses and names a scan found to be one machine.

    A name is what the reverse record of the address says, so its owner's word. One the
    scan gave to several addresses (a generic record for many) says nothing, and is left
    out (`shared`). So is a public address's: whoever holds that address writes its
    record, and could name it after a site the agent watches."""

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
            name: address
            for address, name in pairs
            if name not in self.shared and not ipaddress.ip_address(address).is_global
        }

    def trusted(self, name: str) -> bool:
        """Whether the scan's word that a machine has `name` is taken."""
        return name in self._address

    def machine(self, host: str) -> str:
        """The address of the machine `host` names, or `host` itself."""
        return self._address.get(host, host)


class LikeNames:
    """Names, asked for the ones that could be a name written shorter or longer (`nas`
    and `nas.example.com`). Each is filed under its own starts, so asking compares
    with no name but those it gives."""

    def __init__(self, names: Iterable[str]) -> None:
        self._names = frozenset(name for name in names if not is_address(name))
        self._longer: dict[str, list[str]] = defaultdict(list)
        for name in sorted(self._names):
            for start in _starts(name):
                self._longer[start].append(name)

    def of(self, host: str) -> list[str]:
        """The names `host` could be; none for an address."""
        if is_address(host):
            return []
        shorter = [start for start in _starts(host) if start in self._names]
        return shorter + self._longer.get(host, [])


def _starts(name: str) -> Iterator[str]:
    """What `name` begins with, up to each of its dots."""
    end = name.find(".")
    while end >= 0:
        yield name[:end]
        end = name.find(".", end + 1)
