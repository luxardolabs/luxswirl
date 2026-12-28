"""The stored secrets a check was given, and the one way out for a value.

The server sends each secret beside the check that refers to it, with the origins it may
go to, or the reason it is withheld. A value leaves here only for an origin the secret
names (`value_for`), asked for by the address about to be connected to, never by what
the check's settings say. It is put into no setting, result or log line.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.checks.base import CheckConfigError
from app.shared.secret_mask import SecretMask
from app.shared.secret_reference import Origin


@dataclass(frozen=True)
class GivenSecret:
    """One secret as the server gave it."""

    name: str
    value: str | None = field(repr=False)
    origins: frozenset[Origin]
    allow_unverified_tls: bool
    refused: str | None

    @classmethod
    def read(cls, sent: dict[str, Any]) -> GivenSecret:
        origins = set()
        for text in sent.get("origins") or ():
            try:
                origins.add(Origin.parse(str(text)))
            # swallowed-exceptions: an address only a later server knows is one the value never goes to, and a check for it says so
            except ValueError:
                continue
        value = sent.get("value")
        return cls(
            name=str(sent.get("name")),
            value=value if isinstance(value, str) and value else None,
            origins=frozenset(origins),
            allow_unverified_tls=sent.get("allow_unverified_tls") is True,
            refused=str(sent["refused"]) if sent.get("refused") else None,
        )


class GivenSecrets:
    """The secrets of one check."""

    def __init__(self, sent: object) -> None:
        entries = (
            sent if isinstance(sent, Sequence) and not isinstance(sent, str) else ()
        )
        given = [
            GivenSecret.read(entry) for entry in entries if isinstance(entry, dict)
        ]
        self._by_name = {secret.name: secret for secret in given}
        self.mask = SecretMask(self.values)

    @property
    def values(self) -> list[str]:
        """Every value held."""
        return [s.value for s in self._by_name.values() if s.value is not None]

    def get(self, name: str) -> GivenSecret:
        """The secret, its value there to use.

        Raises:
            CheckConfigError: The server gave none, and why.
        """
        secret = self._by_name.get(name)
        if secret is None:
            raise CheckConfigError(f"The server gave no value for the secret {name}")
        if secret.value is None:
            raise CheckConfigError(
                secret.refused or f"The server withheld the secret {name}"
            )
        return secret

    def value_for(self, name: str, origin: Origin, *, verified: bool) -> str:
        """The secret's value, to be sent to `origin`; `verified`: the connection proves
        who answers, or the origin is one that never does (plain http).

        Raises:
            CheckConfigError: The server gave none, or it may not go there.
        """
        secret = self.get(name)
        if origin not in secret.origins:
            raise CheckConfigError(f"The secret {name} may not be sent to {origin}")
        if not verified and not secret.allow_unverified_tls:
            raise CheckConfigError(
                f"The secret {name} is sent only over TLS that proves who answers"
            )
        assert secret.value is not None  # `get` refused none
        return secret.value


def given_secrets(config: Mapping[str, Any]) -> GivenSecrets:
    """The secrets of a check's `config`; none for one built without."""
    held = config.get("secrets")
    return held if isinstance(held, GivenSecrets) else GivenSecrets(held)


# What the agent itself says in a result, never a target: a password that happens to be
# one of these words must not cost the result its type, or a section its name.
_THE_AGENTS = frozenset(
    {
        "check_id",
        "display_name",
        "check_type",
        "target",
        "error_type",
        "error_kind",
    }
)
# The sections of a result's metrics whose keys the check writes, not its target.
_FIXED_KEYS = frozenset({"mysql", "postgres"})


async def off_the_loop[**P, T](
    mask: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """What `mask` gives, made in a thread: an answer can be more than the agent's loop
    should wait for. With no thread left it is made here, since a result with a secret
    in it, or none at all, would be worse."""
    try:
        return await asyncio.to_thread(mask, *args, **kwargs)
    except RuntimeError:
        return mask(*args, **kwargs)


def without_secrets(result: dict[str, Any], mask: SecretMask) -> dict[str, Any]:
    """`result` with no value of a secret in what a target, a driver or a script put in
    it."""
    if not mask:
        return result
    masked = {
        field: value if field in _THE_AGENTS else mask.value(value)
        for field, value in result.items()
        if field != "metrics"
    }
    metrics = result.get("metrics")
    if isinstance(metrics, dict):
        masked["metrics"] = {
            section: (
                {
                    key: item if key in _THE_AGENTS else mask.value(item)
                    for key, item in said.items()
                }
                if section in _FIXED_KEYS and isinstance(said, dict)
                else mask.value(said)
            )
            for section, said in metrics.items()
        }
    elif "metrics" in result:
        masked["metrics"] = mask.value(metrics)
    return masked
