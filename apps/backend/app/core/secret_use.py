"""What a check does with the stored secrets it refers to: which, and where each goes.

A pure reading of a check's settings. Every place that judges a reference (a save, what
an agent is served) judges what this returns, so none reads a check another way.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.shared.database_login import DatabaseLogin
from app.shared.request_settings import ConnectTo
from app.shared.secret_reference import (
    Origin,
    mentions_secret,
    names_secret,
    referenced,
)

# The settings of each check type that may refer to a secret. The types by name, as
# `check_config` has them: the check model imports this module, so it imports no model.
_REFERRING: dict[str, frozenset[str]] = {
    "mysql": frozenset({"connection_string"}),
    "postgres": frozenset({"connection_string"}),
    "http": frozenset({"headers", "body"}),
    "json": frozenset({"headers", "body"}),
}


@dataclass(frozen=True)
class SecretUse:
    """One secret a check refers to, and every place its value would go."""

    name: str
    origins: tuple[Origin, ...]
    # Whether the check asks to send it where TLS does not prove who answers.
    unverified: bool
    # Whether a script is given it, which may send it anywhere.
    by_script: bool = False


def _texts(value: object) -> list[str]:
    """Every string in `value`, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [
            text for pair in value.items() for part in pair for text in _texts(part)
        ]
    if isinstance(value, list | tuple):
        return [text for item in value for text in _texts(item)]
    return []


def refers_to_secrets(check_type: str, config: Mapping[str, Any] | None) -> bool:
    """Whether a check of this `check_config` refers to a secret where one may be."""
    if check_type == "synthetic":
        return bool((config or {}).get("script_secrets"))
    return any(
        mentions_secret(text)
        for field in _REFERRING.get(check_type, ())
        for text in _texts((config or {}).get(field))
    )


def require_references_placed(
    check_type: str,
    target: str | None,
    config: Mapping[str, Any] | None,
    script_code: str | None = None,
) -> None:
    """Refuse a reference where nothing would replace it, so it would be sent as text.

    Raises:
        ValueError: It names the setting.
    """
    allowed = _REFERRING.get(check_type, frozenset())
    settings = {"target": target, "script_code": script_code, **(config or {})}
    for field, value in settings.items():
        if field not in allowed and any(map(names_secret, _texts(value))):
            if check_type == "synthetic":
                raise ValueError(
                    f"{field} holds no secret: name it in script_secrets, and read it "
                    'in the script as params.secrets["name"]'
                )
            where = " or ".join(sorted(allowed)) or "no setting"
            raise ValueError(
                f"{field} holds no secret: a {check_type} check refers to one in {where}"
            )


def _login_uses(check_type: str, connection_string: str) -> tuple[SecretUse, ...]:
    referenced(connection_string)
    login = DatabaseLogin.parse(connection_string)
    expected = "mysql" if check_type == "mysql" else "postgresql"
    if login.origin.scheme != expected:
        raise ValueError(
            f"A {check_type} check's connection string starts {expected}://"
        )
    return (SecretUse(login.secret, (login.origin,), login.asks_unverified),)


def _request_uses(target: str, config: Mapping[str, Any]) -> tuple[SecretUse, ...]:
    try:
        # Read as the agent's client reads it.
        url = httpx.URL(target)
    except httpx.InvalidURL:
        raise ValueError("The target's host cannot be read") from None
    origins = [Origin.of(url.scheme, url.raw_host.decode("ascii"), url.port)]
    if config.get("connect_to"):
        address = ConnectTo.parse(str(config["connect_to"]))
        origins.append(Origin.of(url.scheme, address.host, address.port))
    texts = _texts([list((config.get("headers") or {}).values()), config.get("body")])
    names = dict.fromkeys(name for text in texts for name in referenced(text))
    unverified = url.scheme == "https" and config.get("verify_ssl") is False
    return tuple(SecretUse(name, tuple(origins), unverified) for name in names)


def secret_uses(
    check_type: str, target: str, config: Mapping[str, Any] | None
) -> tuple[SecretUse, ...]:
    """Each secret a check refers to, with where it goes.

    Raises:
        ValueError: A reference, or what holds it, is not of a form the agent reads
            alike.
    """
    if config is None or not refers_to_secrets(check_type, config):
        return ()
    if check_type == "synthetic":
        named = dict.fromkeys(str(name) for name in config["script_secrets"])
        return tuple(SecretUse(name, (), False, by_script=True) for name in named)
    if check_type in ("http", "json"):
        return _request_uses(target, config)
    return _login_uses(check_type, str(config["connection_string"]))
