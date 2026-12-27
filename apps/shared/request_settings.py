"""What an http or json check sends with its request, and where it connects.

`headers` and `body` are the check's own; `connect_to` is an address dialled in place of
the target's name, which TLS and the `Host` header keep. The server refuses what is no
such thing as a check is saved, and the agent before it connects, by the same rules.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .secret_reference import Origin, referenced

MAX_HEADERS = 50
MAX_HEADER_VALUE = 4096
MAX_BODY = 65_536

# RFC 7230: a header's name.
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,256}")
# The request's own framing, which the client writes, and `Host`: on a front several
# sites share it would send the request to another site than the target.
_THE_CLIENTS = frozenset(
    {
        "host",
        "connection",
        "content-length",
        "expect",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# They ask for a piece of the page, or one packed as the agent does not unpack it: no
# mask finds a secret in either.
_HIDE_FROM_THE_MASK = frozenset({"range", "if-range", "accept-encoding"})
# The methods whose request has no body.
BODILESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

CONNECT_TO_FORM = (
    "connect_to is an address and a port: 10.0.0.5:443, or [2001:db8::5]:443"
)


def is_header_name(text: str) -> bool:
    """Whether HTTP can carry a header of this name."""
    return _TOKEN.fullmatch(text) is not None


def sendable_in_header(value: str) -> bool:
    """Whether HTTP can carry `value` as it is: printable ASCII."""
    return value.isascii() and value.isprintable()


def headers_refusal(
    headers: Mapping[str, str], *, uses_secrets: bool = False
) -> str | None:
    """Why a check cannot send `headers`, or None. No value is quoted."""
    if len(headers) > MAX_HEADERS:
        return f"A check sends at most {MAX_HEADERS} headers"
    seen: set[str] = set()
    for name, value in headers.items():
        if not name:
            return "A header is written Name: value, each on one line"
        if not is_header_name(name):
            return "A header's name holds only letters, digits and dashes"
        lowered = name.lower()
        if lowered in seen:
            return f"The header {name} is named twice"
        seen.add(lowered)
        if lowered == "host":
            return (
                "The Host header is the target's own name: to reach it at another "
                "address, set connect_to"
            )
        if lowered in _THE_CLIENTS:
            return f"The header {name} is the agent's to write"
        if uses_secrets and lowered in _HIDE_FROM_THE_MASK:
            return f"A check that uses a secret sends no {name} header"
        if len(value) > MAX_HEADER_VALUE:
            return f"The header {name} is longer than {MAX_HEADER_VALUE} characters"
        if not sendable_in_header(value) or value != value.strip():
            return (
                f"The header {name} holds a character HTTP cannot carry, or a space "
                "at an end"
            )
    return None


def body_refusal(method: str | None, body: str | None) -> str | None:
    """Why a check cannot send `body`, or None."""
    if not body:
        return None
    if len(body) > MAX_BODY:
        return f"A body is at most {MAX_BODY:,} characters"
    if (method or "GET").upper() in BODILESS_METHODS:
        return (
            f"A {(method or 'GET').upper()} request has no body: choose another method"
        )
    return None


@dataclass(frozen=True)
class ConnectTo:
    """The address dialled in place of the target's name."""

    host: str
    port: int

    @classmethod
    def parse(cls, text: str) -> ConnectTo:
        """The address `text` names.

        Raises:
            ValueError: It names none. The message quotes nothing of it.
        """
        try:
            # As an origin is read: one host and nothing beside it.
            read = Origin.parse(f"http://{text.strip()}")
        except ValueError:
            raise ValueError(CONNECT_TO_FORM) from None
        if not re.search(r":\d{1,5}\Z", text.strip()) or "/" in text:
            raise ValueError(CONNECT_TO_FORM)
        return cls(read.host, read.port)

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


def require_request_of(
    check_type: str,
    *,
    headers: Mapping[str, str] | None,
    body: str | None,
    connect_to: str | None,
    method: str | None,
) -> None:
    """Refuse what a check of `check_type` cannot send. No value is quoted.

    Raises:
        ValueError: It says what is wrong.
    """
    if not (headers or body or connect_to):
        return
    if check_type not in ("http", "json"):
        raise ValueError(
            f"A {check_type} check sends no request: headers, body and connect_to are "
            "an http or json check's"
        )
    texts = (*(headers or {}).values(), body)
    uses_secrets = any(referenced(text) for text in texts)
    refused = headers_refusal(headers or {}, uses_secrets=uses_secrets) or body_refusal(
        method, body
    )
    if refused:
        raise ValueError(refused)
    if connect_to:
        ConnectTo.parse(connect_to)
