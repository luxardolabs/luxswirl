"""The address an install names for its agent (`ip_address`, `LUXSWIRL_IP_ADDRESS`).

An agent in a container sees only the container's own address, and so does a server
beside it, so the install can name its host's.
"""

import ipaddress

from app.shared.logger import get_logger


def configured_address(value: object) -> str | None:
    """The configured address, or None: the server then records the one it sees.
    One that is no address is left out, since the server refuses a registration or a
    heartbeat that names it."""
    if value is None or not str(value).strip():
        return None
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        get_logger("luxswirl.agent").warning(
            "The configured ip_address is no IP address: not reported"
        )
        return None
