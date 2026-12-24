"""
The mail addresses in a line of text, as a person writes them: separated by
commas, each alone or after a name (`Ops <ops@example.com>`), a name with a
comma in it quoted.

The standard reader refuses a whole line for one name that mail would have
quoted (`LuxSwirl [prod] <a@example.com>`), so such an entry is read here and
its name quoted as it is written out.
"""

import re
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.utils import getaddresses

# What stands on either side of the "@" unless the left side is quoted: no
# space, and none of the characters that end an address in a header or a command.
_BARE = re.compile(r'[^\s()<>\[\]:;@\\,"]+')
# The longest address the library's parser is given (RFC 5321 allows 254): its
# time grows with the square of the length.
_LONGEST_SPEC = 320
# A server named by its address: `[192.0.2.1]`, `[IPv6:2001:db8::1]`.
_LITERAL = re.compile(r"\[[0-9A-Za-z:.]+\]")
# The entries of a line: a comma inside quotes separates nothing.
_ENTRY = re.compile(r'(?:"(?:\\.|[^"\\])*+"|[^,])++')
# A name, whatever is in it but another address, and the address after it.
_NAMED = re.compile(r"([^<>]*+)<([^<>]*+)>\s*+")
# An address in brackets, and the text before it, somewhere in a line.
_BRACKETED = re.compile(r"(?<![^<>;])([^<>;]*+)<([^<>]*+)>")
# An address somewhere in text no rule reads; its left side may hold an "@".
_SOMEWHERE = re.compile(
    r'(?<![^\s()<>\[\]:;\\,"])([^\s()<>\[\]:;\\,"]+)@([^\s()<>\[\]:;@\\,"]+)'
)


def _address(name: str, spec: str) -> Address | None:
    local, _, domain = spec.rpartition("@")
    if _BARE.fullmatch(local) and (
        _BARE.fullmatch(domain) or _LITERAL.fullmatch(domain)
    ):
        return Address(name, local, domain)
    if len(spec) > _LONGEST_SPEC:
        return None
    try:
        quoted = Address(name, addr_spec=spec)
    except ValueError, HeaderParseError:
        return None
    return quoted if quoted.username and quoted.domain else None


def _named(entry: str) -> Address | None:
    """An entry with a name the standard reader refuses unquoted, or an address
    with none."""
    if named := _NAMED.fullmatch(entry):
        name, spec = named[1].strip(), named[2].strip()
        # Quotes that are not the whole name's are its own characters.
        whole = len(name) > 1 and name[0] == name[-1] == '"' and '"' not in name[1:-1]
        return _address(name[1:-1] if whole else name, spec)
    return _address("", entry.strip())


def read_addresses(value: str) -> tuple[list[Address], bool]:
    """
    Args:
        value: One line of text

    Returns:
        The addresses mail can be sent to, in order, and whether every entry
        of `value` is one
    """
    # A comma after the last entry separates nothing.
    value = value.strip().rstrip(",")
    entries = [_address(name, spec) for name, spec in getaddresses([value])]
    if None in entries:
        entries = [_named(entry) for entry in _ENTRY.findall(value)]
    usable = [address for address in entries if address is not None]
    return usable, bool(usable) and len(usable) == len(entries)


def find_address(value: str) -> Address | None:
    """The one address to use of a stored line `read_addresses` finds none in:
    the last in angle brackets, with the name before it, else the first found."""
    for before, spec in reversed(_BRACKETED.findall(value)):
        if address := _address(before.strip(' ,"'), spec.strip()):
            return address
    found = _SOMEWHERE.search(value)
    return Address("", found[1], found[2]) if found else None
