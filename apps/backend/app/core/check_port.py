"""Where a check's `port` goes: into a TCP check's stored target, or refused.

A TCP check connects to the `host:port` its target holds, and no column keeps a
port beside it, so a separate `port` is written into the target. A DNS check
keeps `port` as its nameserver's (`check_config`). Every other type's port is
part of its URL or connection string, or it has none, so a `port` sent for one
is refused rather than dropped.
"""

from app.core.exceptions import ValidationException
from app.models.enum_model import CheckType
from app.shared.tcp_target import join_host_port, split_host_port, split_stored

# The longest target a check takes (`CheckCreate.target`): the port joins it
# after the schema has measured what was sent.
_TARGET_MAX = 512

# What no host name holds: a URL's parts, or a user before an `@`.
_NOT_HOST = frozenset("/@?#[]")

_PORT_ELSEWHERE: dict[str, str] = {
    CheckType.HTTP: "write the port in the target URL (https://host:8443/)",
    CheckType.JSON: "write the port in the target URL (https://host:8443/)",
    CheckType.MYSQL: "write the port in the connection string (mysql://user@host:3306/db)",
    CheckType.POSTGRES: (
        "write the port in the connection string (postgres://user@host:5432/db)"
    ),
    CheckType.PING: "a ping has no port; a tcp check tests one",
    CheckType.SYNTHETIC: "write the port in the URL the script opens",
}

_NAME_THE_PORT = (
    "write the target as host:port (db.example.com:5432, [2001:db8::1]:443), "
    "or send `port`"
)


def require_port_used(check_type: str, port: int | None) -> None:
    """Refuse a `port` that a check of this type never reads.

    Raises:
        ValidationException: One was sent for neither a tcp nor a dns check.
    """
    if port is not None and check_type not in (CheckType.TCP, CheckType.DNS):
        where = _PORT_ELSEWHERE.get(check_type, "leave it out")
        raise ValidationException(
            f"`port` is not used by a {check_type} check: {where}"
        )


def tcp_target(target: str, port: int | None, *, stored: bool = False) -> str:
    """The target a TCP check stores: `target` as `host:port`, its port the one
    it holds or `port`. `stored` says the target is one a check already holds: it is
    read as the agent reads it, and `port` takes the place of its own.

    Raises:
        ValidationException: No port anywhere, two that differ, or a target
            that is no host. The message quotes nothing of the target.
    """
    try:
        host, own = (split_stored if stored else split_host_port)(target)
    except ValueError as e:
        raise ValidationException(
            f"Invalid TCP target: {e}; {_NAME_THE_PORT}"
        ) from None
    if not host or not _NOT_HOST.isdisjoint(host) or any(c.isspace() for c in host):
        raise ValidationException(
            f"Invalid TCP target: it must be a host and a port alone; {_NAME_THE_PORT}"
        )
    chosen = own if port is None else port
    if chosen is None:
        raise ValidationException(f"A tcp check needs a port: {_NAME_THE_PORT}")
    if own is not None and own != chosen and not stored:
        raise ValidationException(
            f"The target names port {own} and `port` says {chosen}: send one of "
            "them, or the same in both"
        )
    settled = join_host_port(host, chosen)
    if len(settled) > _TARGET_MAX:
        raise ValidationException(
            f"The target and its port are over {_TARGET_MAX} characters"
        )
    return settled
