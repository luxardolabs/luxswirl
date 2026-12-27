"""The kind of failure an HTTP or JSON check's request ended in, read from the
exception's type and the types of the exceptions behind it, never from its
text, which quotes what the target or its resolver said."""

import socket
import ssl

import httpx

from app.checks._lookups import LookupTimeoutError
from app.checks._process_limit import NoProcessError
from app.checks._request import RedirectRefusedError
from app.checks._ssrf_http import ResponseTooLargeError
from app.shared.check_error import CheckFailureKind
from app.shared.ssrf import SsrfBlockedError
from app.shared.ssrf_http import NoAddressError

# The error of a target that does not parse. It quotes nothing of it.
INVALID_URL = (
    "Invalid URL: its host or port cannot be read. In a user name or password, "
    "write / as %2F, ? as %3F, # as %23 and @ as %40"
)


def _chain(error: BaseException) -> list[BaseException]:
    """`error` and every exception behind it (`__cause__`, else `__context__`),
    each once."""
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and all(current is not each for each in seen):
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def request_error_type(error: BaseException | None) -> CheckFailureKind:
    """The kind of the request failure `error` is; `UNKNOWN_ERROR` for none."""
    if error is None:
        return CheckFailureKind.UNKNOWN_ERROR
    chain = _chain(error)
    if any(isinstance(each, SsrfBlockedError) for each in chain):
        return CheckFailureKind.BLOCKED
    if any(isinstance(each, NoProcessError) for each in chain):
        return CheckFailureKind.AGENT_NO_PROCESS
    if any(
        isinstance(each, LookupTimeoutError | socket.gaierror | NoAddressError)
        for each in chain
    ):
        return CheckFailureKind.NAME_UNRESOLVED
    if any(isinstance(each, ssl.SSLError) for each in chain):
        return CheckFailureKind.TLS_ERROR
    if any(isinstance(each, ConnectionRefusedError) for each in chain):
        return CheckFailureKind.CONNECTION_REFUSED
    if isinstance(error, httpx.TimeoutException) or any(
        isinstance(each, TimeoutError) for each in chain
    ):
        return CheckFailureKind.TIMEOUT_ERROR
    if isinstance(error, httpx.InvalidURL | httpx.UnsupportedProtocol | UnicodeError):
        return CheckFailureKind.INVALID_CONFIG
    if isinstance(
        error, ResponseTooLargeError | RedirectRefusedError | httpx.DecodingError
    ):
        return CheckFailureKind.INVALID_RESPONSE
    if isinstance(error, httpx.RequestError | OSError):
        return CheckFailureKind.CONNECTION_ERROR
    return CheckFailureKind.UNKNOWN_ERROR
