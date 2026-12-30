"""TLS to a database on another machine: what `DATABASE__TLS` asks of every connection.

With it, a connection is encrypted and the server's certificate verified: that a trusted
authority signed it, and for the name in the address. A server that offers no TLS is
refused before the login is sent. The driver by itself does less: with nothing asked, it
takes TLS where the server offers it, from anybody, and plain text where it does not.
"""

import ipaddress
import os
import ssl

from sqlalchemy import make_url

# What an address (`?ssl=`) or PGSSLMODE can ask of the driver, by what it is worth.
_VERIFIED = frozenset({"verify-ca", "verify-full"})
_ENCRYPTED = _VERIFIED | {"require"}


def verifying_context(ca_file: str) -> ssl.SSLContext:
    """What verifies the database's certificate: by the authorities in `ca_file` alone,
    or by the machine's own where it is empty.

    Raises:
        OSError: the file cannot be read, or (`ssl.SSLError`) holds no certificate.
    """
    context = ssl.create_default_context(cafile=ca_file or None)
    # Python's own extra: it refuses an authority made with plain `openssl req -x509`, for
    # an extension that it lacks. What is verified (signature, name, dates) stays.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _hosts(url: str) -> list[str]:
    """The hosts of an address, which can name several, each with its port."""
    address = make_url(url)
    named = address.query.get("host", ())
    several = (named,) if isinstance(named, str) else named
    return [
        host.rpartition(":")[0] if host.count(":") == 1 else host
        for host in (address.host or "", *several)
        if host
    ]


def _is_here(host: str) -> bool:
    """Whether a host is this machine, or compose.yml's own database beside the server."""
    if host in ("localhost", "timescaledb") or host.startswith("/"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def what_is_missing(url: str) -> str | None:
    """What a connection to `url` lacks where nothing but the address asks for TLS; None
    where it lacks nothing, or where the database is on this machine."""
    if all(_is_here(host) for host in _hosts(url)):
        return None
    asked = make_url(url).query.get("ssl") or os.environ.get("PGSSLMODE", "")
    if asked in _VERIFIED:
        return None
    if asked in _ENCRYPTED:
        return "It is encrypted, but nothing verifies the server's certificate"
    return "Nothing requires it to be encrypted, or verifies the server's certificate"
