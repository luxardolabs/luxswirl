"""
HTTP Check Module - Implements HTTP/HTTPS health checks.
"""

import asyncio
import socket
import ssl
import time
import warnings
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.utils import CryptographyDeprecationWarning

from app.agent.http_client import check_client
from app.checks._accepted_status import accepted_statuses
from app.checks._answer_process import answer
from app.checks._answer_query import PageQuestion, Verdict
from app.checks._charset import header_charset
from app.checks._configured_assertions import configured_assertions
from app.checks._kept_answer import kept_answer
from app.checks._lookups import LookupTimeoutError, run_blocking
from app.checks._request_error import INVALID_URL, request_error_type
from app.checks._ssrf_http import ResponseTooLargeError, ssrf_guarded_send
from app.checks._ssrf_policy import ip_allowed, lookup_allowed_addresses
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.accepted_status import AcceptedStatuses
from app.shared.check_error import CheckFailureKind
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

# Kept free at the end of a run's time for building its result, so a late
# certificate read never takes the run past the executor's timeout.
_RESULT_MARGIN_SECONDS = 0.1

logger = get_logger("luxswirl.agent.checks.http")


class HTTPCheck(BaseCheck):
    """Check for HTTP/HTTPS endpoints."""

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate HTTP-specific configuration.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing or invalid
        """
        super().validate_config(config)

        # Check that target is a valid URL
        target = config.get("target", "")
        if not target.startswith(("http://", "https://")):
            raise CheckConfigError(
                "HTTP check target must start with http:// or https://"
            )
        accepted_statuses(config)
        configured_assertions(config)

    async def run(self) -> dict[str, Any]:
        """Execute the HTTP health check.

        An HTTPS target that answered has its certificate read within what is left
        of the check's own time: a read that is late leaves the result without
        certificate details, never fails it.

        Returns:
            A dictionary containing the check result
        """
        # The run's own deadline: the executor gives the whole run `timeout`.
        deadline = time.monotonic() + self.config.get("timeout", 3)
        cfg = self.config
        target = cfg["target"]
        method = cfg.get("method", "GET")
        timeout = cfg.get("timeout", 3)
        retries = cfg.get("retries", 1)
        verify = cfg.get("verify_ssl", True)

        # Optional request parameters
        headers = cfg.get("headers", {})
        body = cfg.get("body")

        # Additional validation options
        validate_options = {
            "accepted": accepted_statuses(cfg),
            "header_checks": cfg.get("header_checks", {}),
            "max_response_time": cfg.get("max_response_time"),
        }

        # A port out of range would reach the connect as an OverflowError;
        # reading it here raises ValueError instead.
        try:
            parsed = urlparse(target)
            _ = parsed.port
        # The parser's message quotes what it read as a port, which can be the start
        # of a password holding a `/`, `?` or `#`.
        except ValueError:
            return self.create_result(
                success=False,
                latency_ms=None,
                error=INVALID_URL,
                error_type=CheckFailureKind.INVALID_CONFIG,
            )

        http_response: httpx.Response | None = None
        last_error: Exception | None = None
        response_data: dict[str, Any] = {}

        # Attempt the request with retries
        for _attempt in range(retries):
            try:
                client = check_client(verify=verify)
                start_time = self.start_timer()

                # SSRF: validate the resolved IP at fetch time — on the initial
                # URL AND every redirect hop — so a create→fetch DNS rebind or a
                # 3xx to 169.254.169.254 can't reach the cloud metadata endpoint.
                http_response = await ssrf_guarded_send(
                    client,
                    method,
                    target,
                    headers=headers,
                    body=body,
                    follow_redirects=cfg.get("follow_redirects", True),
                    timeout=timeout,
                )

                latency = self.stop_timer(start_time)

                # If we got a response, break out of retry loop
                break

            except LookupTimeoutError as e:
                # Named, and not retried: a retry would wait on the same lookup.
                return self.create_result(
                    success=False,
                    latency_ms=None,
                    error=str(e),
                    error_type=CheckFailureKind.NAME_UNRESOLVED,
                )
            except ResponseTooLargeError as e:
                # Not retried: a retry would read as much again.
                return self.create_result(
                    success=False,
                    latency_ms=None,
                    error=str(e),
                    error_type=request_error_type(e),
                )
            except (
                httpx.RequestError,
                SsrfBlockedError,
                # A target httpx refuses: a character a URL cannot hold (a
                # pasted newline or tab), a host name IDNA forbids or cannot
                # encode.
                httpx.InvalidURL,
                UnicodeError,
            ) as e:
                last_error = e
                continue
            # swallowed-exceptions: the failure is the check's result, sent to the
            # server; its traceback goes to DEBUG so a failure that recurs every
            # interval cannot flood the log.
            except Exception as e:
                logger.debug(
                    "HTTP check hit an unexpected error",
                    exc_info=True,
                    extra={"check_name": self.name},
                )
                last_error = e
                continue

        # If we have no response after all retries, return failure
        if http_response is None:
            error_message = (
                f"Failed after {retries} attempts: {str(last_error)}"
                if last_error
                else "Unknown error"
            )
            return self.create_result(
                success=False,
                latency_ms=None,
                error=error_message,
                error_type=request_error_type(last_error),
            )

        # Collect response data
        response_data = {
            "status_code": http_response.status_code,
            "headers": dict(http_response.headers),
            "latency_ms": latency,
            "response_size": len(http_response.content),
        }

        assertions = configured_assertions(cfg)
        judged: Verdict | None = None
        if assertions:
            judged = await answer(
                http_response.content,
                PageQuestion(
                    assertions=assertions,
                    charset=header_charset(http_response),
                    seconds=deadline - time.monotonic(),
                ),
                host=parsed.hostname or "",
            )

        # Validate response
        validation_result = self._validate_response(
            http_response, validate_options, latency, judged
        )

        # Get SSL certificate info for HTTPS targets, in what is left of the run's
        # time, less a margin for the result itself.
        ssl_info = await self._certificate(
            target, timeout, deadline - time.monotonic() - _RESULT_MARGIN_SECONDS
        )
        if ssl_info:
            response_data["ssl_certificate"] = ssl_info

        # Create and return the result with metrics
        return self.create_result(
            success=validation_result["success"],
            latency_ms=latency,
            error=validation_result.get("error"),
            error_type=validation_result.get("error_type"),
            http_status_code=http_response.status_code,
            http_response_time_ms=latency,
            metrics={"response": response_data},
            **({} if validation_result["success"] else kept_answer(cfg, http_response)),
        )

    def _validate_response(
        self,
        response: httpx.Response,
        options: dict[str, Any],
        latency: float,
        judged: Verdict | None,
    ) -> dict[str, Any]:
        """Validate the HTTP response against the expected criteria.

        Args:
            response: The HTTP response object
            options: Validation options dictionary
            latency: The response latency in milliseconds
            judged: The verdict on the assertions; None when there are none

        Returns:
            A dictionary with success status, and on a failure its error message
            and the kind of its first failed criterion as `error_type`
        """
        result: dict[str, Any] = {"success": True}
        errors: list[str] = []
        kinds: list[CheckFailureKind] = []

        # Check status code
        accepted: AcceptedStatuses = options["accepted"]
        if not accepted.allows(response.status_code):
            errors.append(accepted.refusal(response.status_code))
            kinds.append(CheckFailureKind.HTTP_STATUS)

        # Check response time if max is specified
        max_time = options.get("max_response_time")
        if max_time and latency > max_time:
            errors.append(f"Response time {latency}ms > maximum {max_time}ms")
            kinds.append(CheckFailureKind.SLOW_RESPONSE)

        # What the assertions, if there are any, found
        if judged and judged.failure:
            errors.append(judged.error or "An assertion does not hold")
            kinds.append(CheckFailureKind(judged.failure))

        # Check for required headers
        header_checks = options.get("header_checks", {})
        for header, expected_value in header_checks.items():
            if header.lower() not in {h.lower() for h in response.headers}:
                errors.append(f"Required header missing: {header}")
                kinds.append(CheckFailureKind.CONTENT_MISMATCH)
            else:
                actual_value = response.headers.get(header)
                if actual_value != expected_value:
                    errors.append(
                        f"Header {header}: {actual_value} != expected {expected_value}"
                    )
                    kinds.append(CheckFailureKind.CONTENT_MISMATCH)

        # If we have any errors, the check fails
        if errors:
            result["success"] = False
            result["error"] = "; ".join(errors)
            result["error_type"] = kinds[0]

        return result

    @staticmethod
    async def _certificate(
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
            parsed = urlparse(target)
            hostname = parsed.hostname
            port = parsed.port or 443
        except ValueError:
            return None
        if not hostname:
            return None
        # The read's thread stops at the same moment its caller does.
        deadline = time.monotonic() + seconds
        try:
            async with asyncio.timeout(seconds):
                addresses = await lookup_allowed_addresses(hostname)
                if not addresses:
                    return None
                return await run_blocking(
                    HTTPCheck._read_certificate,
                    hostname,
                    port,
                    tuple(addresses),
                    timeout,
                    deadline,
                    seconds=seconds,
                )
        # swallowed-exceptions: certificate details are enrichment; the result stands
        # without them, and the request already met any refusal or failure here.
        except TimeoutError, OSError, SsrfBlockedError, CheckConfigError:
            return None

    @staticmethod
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

    @staticmethod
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
                    (address, port), timeout=HTTPCheck._seconds_left(timeout, deadline)
                )
            except OSError as e:
                last = e
                if deadline is not None and deadline <= time.monotonic():
                    break
        raise last

    @staticmethod
    def _read_certificate(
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
            with HTTPCheck._vetted_connection(
                addresses, port, timeout, deadline
            ) as sock:
                # The handshake gets what is left, not a fresh `timeout`.
                sock.settimeout(HTTPCheck._seconds_left(timeout, deadline))
                # A certificate has no name that ends in a dot, as a fully qualified one may.
                name = hostname.rstrip(".")
                with context.wrap_socket(sock, server_hostname=name) as ssock:
                    # Get cert in binary form (works even with CERT_NONE)
                    der_cert = ssock.getpeercert(binary_form=True)

                    if not der_cert:
                        return None

                    # Parse the DER certificate using cryptography library
                    # Suppress warning about NULL parameters in signature (common with IPMI/BMC certs)
                    with warnings.catch_warnings():
                        warnings.filterwarnings(
                            "ignore", category=CryptographyDeprecationWarning
                        )
                        cert = x509.load_der_x509_certificate(
                            der_cert, default_backend()
                        )

                    # Extract expiration dates (use UTC versions)
                    not_after = cert.not_valid_after_utc
                    not_before = cert.not_valid_before_utc

                    # OpenSSL's notAfter format (e.g. "Nov 10 22:56:57 2025 GMT"), the one
                    # the server's app/core/ssl_expiry.py reads first (it also reads ISO 8601)
                    expiration_date = not_after.strftime("%b %d %H:%M:%S %Y GMT")
                    valid_from = not_before.strftime("%b %d %H:%M:%S %Y GMT")

                    # Extract subject Common Name
                    subject_cn = hostname
                    try:
                        cn_value = cert.subject.get_attributes_for_oid(
                            x509.NameOID.COMMON_NAME
                        )[0].value
                        subject_cn = str(cn_value) if cn_value is not None else hostname
                    except IndexError, AttributeError:
                        pass

                    # Extract issuer Organization or Common Name
                    issuer_name = "Unknown"
                    try:
                        # Try Organization first
                        org_value = cert.issuer.get_attributes_for_oid(
                            x509.NameOID.ORGANIZATION_NAME
                        )[0].value
                        issuer_name = (
                            str(org_value) if org_value is not None else "Unknown"
                        )
                    except IndexError, AttributeError:
                        try:
                            # Fall back to Common Name
                            cn_value = cert.issuer.get_attributes_for_oid(
                                x509.NameOID.COMMON_NAME
                            )[0].value
                            issuer_name = (
                                str(cn_value) if cn_value is not None else "Unknown"
                            )
                        except IndexError, AttributeError:
                            pass

                    return {
                        "expiration_date": expiration_date,
                        "valid_from": valid_from,
                        "issuer": issuer_name,
                        "subject": subject_cn,
                    }

        # swallowed-exceptions: certificate details are enrichment — the HTTP result stands without them
        except Exception:
            # Certificate details are enrichment on top of the HTTP result — a
            # check that reached the endpoint still passed. The comment here
            # used to promise a log line that was never written.
            logger.debug("Could not extract SSL certificate details", exc_info=True)
            return None
