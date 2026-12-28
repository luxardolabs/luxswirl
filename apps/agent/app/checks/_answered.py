"""What an http or json check reports of the answer it was given: its status, time,
headers and size, and the certificate the target presents.

Read for a failed check too, wherever an answer came: a certificate about to expire
is news whatever the page held.
"""

import asyncio
import socket
import ssl
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.checks._certificate import certificate_details
from app.checks._lookups import run_blocking
from app.checks._process_limit import NoProcessError
from app.checks._request import RequestSettings
from app.checks._ssrf_http import CERTIFICATE
from app.checks._ssrf_policy import ip_allowed, lookup_allowed_addresses
from app.checks.base import CheckConfigError
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

# Kept free at the end of a run's time for building its result, so a late
# certificate read never takes the run past the executor's timeout.
_RESULT_MARGIN_SECONDS = 0.1

logger = get_logger("luxswirl.agent.checks.answered")


async def answered(
    response: httpx.Response,
    sending: RequestSettings,
    target: str,
    *,
    latency: float,
    timeout: float,
    deadline: float,
) -> dict[str, Any]:
    """The fields of a check's result that tell of `response`, the answer `target` gave
    in `latency` milliseconds to what `sending` holds.

    The certificate of an HTTPS target is read within what is left before `deadline`
    (a `time.monotonic()`), less a margin for the result itself: a read that is late
    leaves the result without certificate details, never fails it.
    """
    told = {
        "status_code": response.status_code,
        "headers": dict(response.headers),
        "latency_ms": latency,
        "response_size": len(response.content),
    }
    if sending.connect_to is None:
        certificate = await certificate_of(
            target, timeout, deadline - time.monotonic() - _RESULT_MARGIN_SECONDS
        )
    else:
        # The one the request's own connection was given: the name leads elsewhere.
        certificate = _details_of(
            response.extensions.get(CERTIFICATE), urlparse(target).hostname or ""
        )
    if certificate:
        told["ssl_certificate"] = certificate
    return {
        "http_status_code": response.status_code,
        "http_response_time_ms": latency,
        "metrics": {"response": told},
    }


async def certificate_of(
    target: str, timeout: float, seconds: float
) -> dict[str, Any] | None:
    """The certificate details of an HTTPS `target`, read within `seconds`.

    The host is looked up as every check's is (shared, on the lookup pool,
    under the SSRF policy), and the blocking read gets the addresses it may
    connect to. None when it is not HTTPS, has no allowed address, or the read
    is late or fails: the details are enrichment on top of the result.
    """
    if seconds <= 0 or not target.startswith("https://"):
        return None
    try:
        url = httpx.URL(target)
        # The name as the request asked for it: a host in letters of its own has
        # another one by Python's older rules, which can be somebody else's.
        hostname = url.raw_host.decode("ascii")
    except httpx.InvalidURL, UnicodeError:
        return None
    if not hostname:
        return None
    port = url.port or 443
    # The read's thread stops at the same moment its caller does.
    deadline = time.monotonic() + seconds
    try:
        async with asyncio.timeout(seconds):
            addresses = await lookup_allowed_addresses(hostname)
            if not addresses:
                return None
            return await run_blocking(
                read_certificate,
                hostname,
                port,
                tuple(addresses),
                timeout,
                deadline,
                seconds=seconds,
            )
    # swallowed-exceptions: certificate details are enrichment; the result stands
    # without them, and the request already met any refusal or failure here.
    except (
        TimeoutError,
        OSError,
        SsrfBlockedError,
        CheckConfigError,
        # No thread left for the read.
        NoProcessError,
    ):
        return None


def _seconds_left(timeout: float, deadline: float | None) -> float:
    """`timeout`, cut to what is left before `deadline` (a `time.monotonic()`).

    Raises:
        TimeoutError: The deadline has passed.
    """
    if deadline is None:
        return timeout
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("The certificate read ran out of time")
    return min(timeout, left)


def _vetted_connection(
    addresses: tuple[str, ...],
    port: int,
    timeout: float,
    deadline: float | None = None,
) -> socket.socket:
    """A TCP connection to the first of `addresses` that answers, each judged
    under the SSRF policy as it is when the connection opens, and none tried
    past `deadline`.

    Raises:
        OSError: No allowed address answers in time.
    """
    last: OSError = OSError("No allowed address")
    for address in addresses:
        if not ip_allowed(address):
            continue
        try:
            return socket.create_connection(
                (address, port), timeout=_seconds_left(timeout, deadline)
            )
        except OSError as e:
            last = e
            if deadline is not None and deadline <= time.monotonic():
                break
    raise last


def read_certificate(
    hostname: str,
    port: int,
    addresses: tuple[str, ...],
    timeout: float,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    """
    Read the certificate `hostname` presents on one of `addresses`. It blocks:
    run it on the lookup pool.

    Args:
        hostname: The name presented for SNI
        port: The TLS port
        addresses: The addresses the SSRF policy allowed for `hostname`
        timeout: Connection timeout in seconds
        deadline: A `time.monotonic()` past which the read gives up, so its
            thread is free when its caller stops waiting

    Returns:
        Dictionary with cert info or None on error
    """
    try:
        # Create SSL context
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # Don't verify for info gathering

        # Connect on an address the SSRF policy allows (never the name, which
        # would be resolved again), presenting the name for SNI.
        with _vetted_connection(addresses, port, timeout, deadline) as sock:
            # The handshake gets what is left, not a fresh `timeout`.
            sock.settimeout(_seconds_left(timeout, deadline))
            # A certificate has no name that ends in a dot, as a fully qualified one may.
            name = hostname.rstrip(".")
            with context.wrap_socket(sock, server_hostname=name) as ssock:
                # Get cert in binary form (works even with CERT_NONE)
                der_cert = ssock.getpeercert(binary_form=True)

                return _details_of(der_cert, hostname)

    # swallowed-exceptions: certificate details are enrichment — the result stands without them
    except Exception:
        logger.debug("Could not extract SSL certificate details", exc_info=True)
        return None


def _details_of(der_cert: bytes | None, hostname: str) -> dict[str, Any] | None:
    """What a result says of a certificate; None for none, or one that cannot be
    read, since the details are enrichment on top of the result."""
    if not der_cert:
        return None
    try:
        return certificate_details(der_cert, hostname)
    # swallowed-exceptions: certificate details are enrichment — the result stands without them
    except ValueError, TypeError:
        logger.debug("Could not read SSL certificate details", exc_info=True)
        return None
