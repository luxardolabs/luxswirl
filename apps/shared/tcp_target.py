"""A TCP check's target: `host:port`, an IPv6 address in brackets
(`[2001:db8::1]:443`).

It is the one stored form of where a TCP check connects. The server writes it
(`app.core.check_port`) and the agent reads it (`app.agent.check_manager`), so
both split it here.
"""

import ipaddress

MAX_PORT = 65535
_SCHEME = "tcp://"
# What a URL holds and a host and port do not: a path, a query, a user. Any of them
# can carry a credential, so a target with one is refused, never cut to its host.
_URL_PARTS = frozenset("/?#@")


def is_ipv6_address(text: str) -> bool:
    """Whether `text` is an IPv6 address, without brackets."""
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def split_host_port(target: str) -> tuple[str, int | None]:
    """The host `target` names, an IPv6 address without its brackets, and its
    port, or None when it names none.

    A leading `tcp://` is dropped. An IPv6 address outside brackets is an
    address with no port: its last group is not told from one.

    Raises:
        ValueError: A URL's path, query or user, a port that is no number from 1
            to 65535, or brackets that hold no IPv6 address. The message quotes
            nothing of the target.
    """
    text = target.strip()
    if text.lower().startswith(_SCHEME):
        text = text[len(_SCHEME) :].removesuffix("/")
    if not _URL_PARTS.isdisjoint(text):
        raise ValueError("it must be a host and a port alone")
    if text.startswith("["):
        host, closed, rest = text[1:].partition("]")
        if not closed or not is_ipv6_address(host):
            raise ValueError("the brackets must hold an IPv6 address")
        if not rest:
            return host, None
        if not rest.startswith(":"):
            raise ValueError("only :port can follow the brackets")
        return host, _port(rest[1:])
    if ":" not in text or is_ipv6_address(text):
        return text, None
    host, _, port = text.rpartition(":")
    return host.strip(), _port(port)


def split_stored(target: str) -> tuple[str, int | None]:
    """`split_host_port`, for a target already stored: an IPv6 address written
    outside brackets with a port behind it (`2001:db8::1:443`) is read as both
    when what is before the last colon is an address of its own.

    Raises:
        ValueError: As `split_host_port`.
    """
    host, port = split_host_port(target)
    if port is None and not target.strip().startswith("["):
        before, _, last = host.rpartition(":")
        if is_ipv6_address(before) and _is_port(last):
            return before, int(last)
    return host, port


def join_host_port(host: str, port: int) -> str:
    """`host` and `port` as a TCP target."""
    return f"[{host}]:{port}" if is_ipv6_address(host) else f"{host}:{port}"


def _is_port(text: str) -> bool:
    # The length first: int() refuses a very long number with an error of its own.
    digits = text.strip().lstrip("0")
    return (
        digits.isascii()
        and digits.isdigit()
        and len(digits) <= len(str(MAX_PORT))
        and int(digits) <= MAX_PORT
    )


def _port(text: str) -> int:
    if not _is_port(text):
        raise ValueError(f"the port must be a number from 1 to {MAX_PORT}")
    return int(text)
