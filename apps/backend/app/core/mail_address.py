"""
The mail addresses in a line of text, as a person writes them: separated by
commas, each alone or after a name (`Ops <ops@example.com>`), a name with a
comma in it quoted.
"""

import re
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.utils import getaddresses

# What stands on either side of the "@" unless the left side is quoted: no
# space, and none of the characters that end an address in a header or a command.
_BARE = re.compile(r'[^\s()<>\[\]:;@\\,"]+')


def _address(name: str, spec: str) -> Address | None:
    local, _, domain = spec.rpartition("@")
    if _BARE.fullmatch(local) and _BARE.fullmatch(domain):
        return Address(name, local, domain)
    try:
        quoted = Address(name, addr_spec=spec)
    except ValueError, HeaderParseError:
        return None
    return quoted if quoted.username and quoted.domain else None


def read_addresses(value: str) -> tuple[list[Address], bool]:
    """
    Args:
        value: One line of text

    Returns:
        The addresses mail can be sent to, in order, and whether every entry
        of `value` is one
    """
    entries = [_address(name, spec) for name, spec in getaddresses([value])]
    usable = [address for address in entries if address is not None]
    return usable, bool(usable) and len(usable) == len(entries)
