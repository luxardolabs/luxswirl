"""A database check's connection string whose password is a stored secret.

The value is never put into the URL: a password holding an `@` or a `/` would name
another host, and a driver looks that host up and offers it what is left. So the URL
that holds the reference is read here, by one strict form, and the driver is given its
parts one by one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote

from .mysql_url import TLS_OFF, TLS_ON
from .secret_reference import NAME_PATTERN, Origin

LOGIN_FORM = (
    "A connection string whose password is a secret is written "
    "postgresql://user:{{secret:name}}@host:port/database (or mysql://): one host, the "
    "secret as the whole password, and no option but sslmode or application_name "
    "(PostgreSQL) or ssl (MySQL)"
)

_LOGIN = re.compile(
    r"(?P<scheme>[A-Za-z]+)://(?P<user>[^:/?#@\s\\{}]+)"
    r":\{\{\s*secret:\s*(?P<secret>" + NAME_PATTERN + r")\s*\}\}"
    r"@(?P<host>\[[0-9A-Fa-f:.]+\]|[^:/?#@,\s\\\[\]{}%]+)(?::(?P<port>\d{1,5}))?"
    r"(?:/(?P<database>[^/?#\s\\{}]*))?(?:\?(?P<options>[^#\s\\{}]*))?"
)
_OPTIONS = {
    "postgresql": frozenset({"sslmode", "application_name"}),
    "mysql": frozenset({"ssl"}),
}
_VERIFIED_MODE = "verify-full"


@dataclass(frozen=True)
class DatabaseLogin:
    """What a driver is given, but for the password: the name of its secret."""

    origin: Origin
    user: str
    secret: str
    database: str
    options: dict[str, str]

    @classmethod
    def parse(cls, connection_string: str) -> DatabaseLogin:
        """The login `connection_string` names.

        Raises:
            ValueError: It is not of the one form. The message quotes nothing of it.
        """
        read = _LOGIN.fullmatch(connection_string.strip(" "))
        if read is None:
            raise ValueError(LOGIN_FORM)
        port = int(read["port"]) if read["port"] else None
        if port is not None and not 1 <= port <= 65535:
            raise ValueError(LOGIN_FORM)
        origin = Origin.of(read["scheme"], read["host"].strip("[]"), port)
        if origin.scheme in ("http", "https"):
            raise ValueError(LOGIN_FORM)
        options: dict[str, str] = {}
        for pair in filter(None, (read["options"] or "").split("&")):
            name, _, value = pair.partition("=")
            if name not in _OPTIONS[origin.scheme] or name in options or not value:
                raise ValueError(LOGIN_FORM)
            options[name] = unquote(value)
        if options.get("ssl", "true").lower() not in TLS_ON | TLS_OFF:
            raise ValueError(LOGIN_FORM)
        is_mysql = origin.scheme == "mysql"
        return cls(
            origin=origin,
            # A MySQL check uses both names as they are written.
            user=read["user"] if is_mysql else unquote(read["user"]),
            secret=read["secret"],
            database=(
                (read["database"] or "")
                if is_mysql
                else unquote(read["database"] or "")
            ),
            options=options,
        )

    @property
    def asks_unverified(self) -> bool:
        """Whether its options ask for less than TLS with the server verified. One
        that names no such option asks for nothing."""
        if self.origin.scheme == "mysql":
            return self.options.get("ssl", "true").lower() in TLS_OFF
        return self.options.get("sslmode", _VERIFIED_MODE) != _VERIFIED_MODE

    @property
    def asks_for_tls(self) -> bool:
        """Whether its options ask for TLS with the server verified."""
        named = "ssl" if self.origin.scheme == "mysql" else "sslmode"
        return named in self.options and not self.asks_unverified
