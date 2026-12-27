"""What an http or json check sends, made at the moment it is sent.

A reference to a stored secret stays a reference in the check's config; its value is
put into the request alone, once the address about to be asked is known to be one the
secret may go to.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.checks._secrets import GivenSecrets, given_secrets
from app.checks.base import CheckConfigError
from app.shared.request_settings import (
    ConnectTo,
    body_refusal,
    headers_refusal,
    sendable_in_header,
)
from app.shared.secret_reference import Origin, filled, referenced


class RedirectRefusedError(httpx.RequestError):
    """The answer redirects to another address, and the request may not go on there."""


def origin_of(url: httpx.URL) -> Origin:
    """Where a request for `url` connects, as the client reads it.

    Raises:
        CheckConfigError: It names no host a client can be sent to.
    """
    try:
        # The name asked for, never as `url.host` reads it back: that is another name
        # once it is put in letters.
        return Origin.of(url.scheme, url.raw_host.decode("ascii"), url.port)
    except ValueError:
        raise CheckConfigError("The target's host cannot be read") from None


def _place(url: httpx.URL) -> tuple[str, bytes, int]:
    """The scheme, host and port `url` is asked at, as the client compares them."""
    return url.scheme, url.raw_host, url.port or (443 if url.scheme == "https" else 80)


def _in_json(value: str) -> str:
    return json.dumps(value)[1:-1]


@dataclass(frozen=True)
class RequestSettings:
    """The headers, body and address of one check, and the secrets in them."""

    headers: Mapping[str, str] = field(default_factory=dict)
    body: str | None = None
    connect_to: ConnectTo | None = None
    secrets: GivenSecrets = field(default_factory=lambda: GivenSecrets(None))
    verify: bool = True

    @classmethod
    def read(cls, config: dict[str, Any]) -> RequestSettings:
        """The settings of a check's `config`.

        Raises:
            CheckConfigError: They are none an agent can send.
        """
        headers, body = config.get("headers") or {}, config.get("body")
        if not isinstance(headers, dict) or not all(
            isinstance(part, str) for pair in headers.items() for part in pair
        ):
            raise CheckConfigError("The check's headers must be names and texts")
        if isinstance(body, dict | list):
            body = json.dumps(body)
        if body is not None and not isinstance(body, str):
            raise CheckConfigError("The check's body must be text")
        address = config.get("connect_to")
        try:
            settings = cls(
                headers=dict(headers),
                body=body or None,
                connect_to=ConnectTo.parse(str(address)) if address else None,
                secrets=given_secrets(config),
                verify=config.get("verify_ssl", True),
            )
            refused = headers_refusal(
                settings.headers, uses_secrets=bool(settings.names)
            ) or body_refusal(config.get("method"), settings.body)
        except ValueError as e:
            raise CheckConfigError(str(e)) from None
        if refused:
            raise CheckConfigError(refused)
        return settings

    @property
    def names(self) -> tuple[str, ...]:
        """The secrets the headers and body refer to. Raises ValueError for a reference
        that names none."""
        texts = (*self.headers.values(), self.body)
        return tuple(dict.fromkeys(name for text in texts for name in referenced(text)))

    def _values(self, url: httpx.URL, *, upgraded: bool = False) -> dict[str, str]:
        """Each secret's value, to be sent for `url`. `upgraded`: it is the target's host
        moved to https, which is asked at its own address: `connect_to` stands for the
        target's port alone.

        Raises:
            CheckConfigError: One was not given, or may not go there.
        """
        if not self.names:
            return {}
        origins = [origin_of(url)]
        if self.connect_to is not None and not upgraded:
            origins.append(
                Origin.of(url.scheme, self.connect_to.host, self.connect_to.port)
            )
        verified = self.verify or url.scheme != "https"
        return {
            name: self.secrets.value_for(name, origin, verified=verified)
            for name in self.names
            for origin in origins
        }

    def filled_for(self, url: httpx.URL) -> tuple[dict[str, str], str | None]:
        """The headers and body to send for `url`, each secret in its place.

        Raises:
            CheckConfigError: A secret was not given, may not go there, or holds what
                a header cannot carry.
        """
        values = self._values(url)
        in_headers = {n for text in self.headers.values() for n in referenced(text)}
        for name in sorted(in_headers):
            if not sendable_in_header(values[name]):
                raise CheckConfigError(
                    f"The secret {name} holds a character a header cannot carry"
                )
        headers = {name: filled(text, values) for name, text in self.headers.items()}
        body = self.body
        if body and referenced(body):
            body = filled(body, values, self._as_the_body_writes())
        return headers, body

    def _as_the_body_writes(self) -> Callable[[str], str]:
        """How a value is written into the body so that it stays one value there."""
        kind = next(
            (v for n, v in self.headers.items() if n.lower() == "content-type"), ""
        )
        if kind.lower().startswith("application/x-www-form-urlencoded"):
            return quote_plus
        try:
            json.loads(self.body or "")
        except ValueError:
            return str
        return _in_json

    def goes_on_to(self, first: httpx.URL, then: httpx.URL, has_body: bool) -> bool:
        """Whether a redirect from `first` to `then` still carries the headers: the same
        address, or the same host moved from http to https.

        Raises:
            RedirectRefusedError: It leads elsewhere, and what the check sends may not
                go along: a secret (which the new URL itself may hold), or a body.
            CheckConfigError: As `filled_for`, for the same host on https.
        """
        before, after = _place(first), _place(then)
        host = before[1]
        upgraded = (before, after) == (("http", host, 80), ("https", host, 443))
        if before == after or upgraded:
            if self.names and upgraded:
                self._values(then, upgraded=True)
            return True
        if self.names:
            raise RedirectRefusedError(
                "The answer redirects to another address, and this check's secret "
                "does not go there: give the address it ends at as the target"
            )
        if has_body and self.body:
            raise RedirectRefusedError(
                "The answer redirects to another address, which is not sent this "
                "check's body: give the address it ends at as the target"
            )
        return False
