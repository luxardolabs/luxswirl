"""How a check names a stored secret, and where a secret may go.

`{{secret:name}}` in a setting stands for the value of the secret `name`. The server
judges a reference as it is saved and as it is served, and the agent as it is sent:
both read it, and the origins a secret may go to, by this module alone.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlsplit

import httpx

# A name an environment variable, a URL and a log line can all hold.
NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_NAME = re.compile(NAME_PATTERN)
_REFERENCE = re.compile(r"\{\{\s*secret:\s*(" + NAME_PATTERN + r")\s*\}\}")
# What was meant as a reference, whether or not it reads as one.
_MEANT = re.compile(r"\{\{\s*secret\b", re.IGNORECASE)

# Each scheme an origin takes, with its port when none is named and the name it is
# compared by.
_SCHEMES: dict[str, tuple[str, int]] = {
    "http": ("http", 80),
    "https": ("https", 443),
    "postgres": ("postgresql", 5432),
    "postgresql": ("postgresql", 5432),
    "mysql": ("mysql", 3306),
    "mariadb": ("mysql", 3306),
}
_HOST = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?")

ORIGIN_FORM = (
    "An origin is a scheme, a host and, unless it is the scheme's own, a port: "
    "https://api.example.com, http://10.0.0.5:8123, postgresql://db.example.com"
)


def is_name(text: str) -> bool:
    """Whether `text` can name a secret."""
    return _NAME.fullmatch(text) is not None


def mentions_secret(text: str | None) -> bool:
    """Whether `text` refers to a secret, or was meant to."""
    return bool(text) and _MEANT.search(text or "") is not None


def names_secret(text: str | None) -> bool:
    """Whether `text` holds a whole reference to a secret, as a page's own `{{secret}}`
    is not."""
    return bool(text) and _REFERENCE.search(text or "") is not None


def referenced(text: str | None) -> tuple[str, ...]:
    """The secrets `text` refers to, each once, in the order it names them.

    Raises:
        ValueError: It holds a reference that names no secret.
    """
    if not text or not mentions_secret(text):
        return ()
    if mentions_secret(_REFERENCE.sub("", text)):
        raise ValueError(
            "A reference to a secret is written {{secret:name}}, the name of letters, "
            "digits, dots, dashes and underscores"
        )
    return tuple(dict.fromkeys(_REFERENCE.findall(text)))


# What stands beside a reference and is no credential itself: an `Authorization`'s scheme.
_BESIDE = re.compile(r"(?:Bearer|Basic|Token|ApiKey)?\s*", re.IGNORECASE)


def refers_alone(text: str) -> bool:
    """Whether `text` holds a reference to a secret and nothing that could be a
    credential of its own."""
    return (
        bool(_REFERENCE.search(text))
        and _BESIDE.fullmatch(_REFERENCE.sub("", text)) is not None
    )


def filled(
    text: str, values: Mapping[str, str], put: Callable[[str], str] = str
) -> str:
    """`text` with each reference replaced by its value in `values`, as `put` writes it.

    Raises:
        KeyError: `values` has none for a name.
    """
    return _REFERENCE.sub(lambda found: put(values[found.group(1)]), text)


def _in_ascii(name: str) -> str:
    """`name`, in letters of its own, as DNS holds it.

    Two rules write it, the older one the system resolver's and the newer one the HTTP
    client's, and of some names (`straße`) they make two, which two people can own.
    Such a name is refused: its owner writes the one meant.

    Raises:
        ValueError: It is no name, or two.
    """
    try:
        older = name.encode("idna").decode().lower()
        newer = httpx.URL(scheme="http", host=name).raw_host.decode("ascii").lower()
    except UnicodeError, httpx.InvalidURL:
        raise ValueError(ORIGIN_FORM) from None
    if older != newer:
        raise ValueError(
            "This host can be read as two names: write the one meant as DNS holds it, "
            f"{newer} or {older}"
        )
    return newer


def _host(host: str) -> str:
    """`host` as it is compared.

    Raises:
        ValueError: It is neither an address nor a name.
    """
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if "%" in host or ":" in host:
        raise ValueError(ORIGIN_FORM)
    name = host.rstrip(".").lower()
    if not name.isascii():
        name = _in_ascii(name)
    if not name or not all(_HOST.fullmatch(label) for label in name.split(".")):
        raise ValueError(ORIGIN_FORM)
    return name


@dataclass(frozen=True)
class Origin:
    """A scheme, host and port: one place a secret may go."""

    scheme: str
    host: str
    port: int

    @classmethod
    def of(cls, scheme: str, host: str, port: int | None) -> Self:
        """The origin a client connects to.

        Raises:
            ValueError: It is no place a secret can go.
        """
        if scheme.lower() not in _SCHEMES:
            raise ValueError(ORIGIN_FORM)
        name, default = _SCHEMES[scheme.lower()]
        return cls(name, _host(host), port or default)

    @classmethod
    def parse(cls, text: str) -> Self:
        """The origin `text` names, and nothing beside it.

        Raises:
            ValueError: It names none, or a user, a path, a query or a wildcard too.
        """
        if any(ch.isspace() or not ch.isprintable() for ch in text) or "\\" in text:
            raise ValueError(ORIGIN_FORM)
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            raise ValueError(ORIGIN_FORM) from None
        beside = parts.path.strip("/") or parts.query or parts.fragment
        if port == 0:
            raise ValueError(ORIGIN_FORM)
        if "@" in text or "?" in text or "#" in text or beside or not parts.hostname:
            raise ValueError(ORIGIN_FORM)
        return cls.of(parts.scheme, parts.hostname, port)

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        if self.port == _SCHEMES[self.scheme][1]:
            return f"{self.scheme}://{host}"
        return f"{self.scheme}://{host}:{self.port}"
