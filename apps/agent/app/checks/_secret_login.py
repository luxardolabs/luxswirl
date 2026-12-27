"""The login of a database check whose password is a stored secret."""

import ssl
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from app.checks._secrets import given_secrets
from app.checks.base import CheckConfigError
from app.shared.database_login import DatabaseLogin
from app.shared.secret_reference import mentions_secret


@lru_cache(maxsize=1)
def _verifying() -> ssl.SSLContext:
    """The TLS context that verifies the server, made once: that reads the CA store."""
    return ssl.create_default_context()


@dataclass(frozen=True)
class SecretLogin:
    """What the driver is given, part by part: the value is never in a URL."""

    login: DatabaseLogin
    password: str = field(repr=False)
    # Verifies the server; None where the secret allows less and the connection string
    # does not ask for this.
    tls: ssl.SSLContext | None

    @property
    def address(self) -> str:
        """A URL of the host alone, for the SSRF policy."""
        return str(self.login.origin)


def secret_login(connection_string: str, config: dict[str, Any]) -> SecretLogin | None:
    """The login of a connection string that refers to a secret; None for one that does
    not. With no word on TLS, or a secret that allows no less, the server is verified.

    Raises:
        CheckConfigError: The string is not of the one form, or its secret was not given
            or may not go there.
    """
    if not mentions_secret(connection_string):
        return None
    try:
        login = DatabaseLogin.parse(connection_string)
    except ValueError as e:
        raise CheckConfigError(str(e)) from None
    secrets = given_secrets(config)
    secret = secrets.get(login.secret)
    verify = not login.asks_unverified and (
        login.asks_for_tls or not secret.allow_unverified_tls
    )
    password = secrets.value_for(login.secret, login.origin, verified=verify)
    return SecretLogin(login, password, _verifying() if verify else None)
