"""
TCP Check Module - Implements TCP connection health checks.
"""

import asyncio
import contextlib
import functools
import socket
import ssl
import time
from typing import Any

from app.checks._certificate import certificate_details
from app.checks._connect_time import handshake_ms
from app.checks._lookups import LookupTimeoutError, run_blocking
from app.checks._process_limit import NoProcessError
from app.checks._ssrf_policy import assert_ip_allowed, ip_allowed, is_address
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.check_error import CheckFailureKind
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

logger = get_logger("luxswirl.agent.checks.tcp")

# How long a connection may take to close.
_CLOSE_SECONDS = 1.0
# What is kept of the run's timeout to say that the handshake did not finish in it: the
# executor cuts the run off at the timeout itself, and says that alone. A twentieth of
# it when that is more: a busy agent's timers run late.
_RESULT_MARGIN_SECONDS = 0.1


type AddressInfo = tuple[Any, ...]


def _timed_lookup(host: str, port: int) -> tuple[list[AddressInfo], float]:
    """`host`'s addresses, and the milliseconds the resolver took. Timed in the
    thread it runs on, so the wait for a thread or the event loop is not in it."""
    begun = time.perf_counter()
    infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    return list(infos), round((time.perf_counter() - begun) * 1000, 2)


class EchoTestError(ValueError):
    """The endpoint's answer to `send_string` failed the check: no reply in
    time, a broken exchange, or a reply without `expect_string`, named by
    `error_type`."""

    def __init__(self, message: str, error_type: CheckFailureKind) -> None:
        super().__init__(message)
        self.error_type = error_type


class HandshakeError(OSError):
    """The connection opened, and TLS on it did not."""


# What an SSL error calls a server that answered with something other than TLS.
_NOT_TLS = frozenset({"WRONG_VERSION_NUMBER", "PACKET_LENGTH_TOO_LONG"})


@functools.cache
def _any_certificate() -> ssl.SSLContext:
    """TLS that takes whatever certificate comes: it is read, not relied on, since
    nothing is sent, and a self-signed one expires as any does. One for every check,
    without the system's CAs: loading them takes 10 ms of the event loop."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class TCPCheck(BaseCheck):
    """Check for TCP port availability."""

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate TCP-specific configuration.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing
        """
        super().validate_config(config)

        if "port" not in config:
            raise CheckConfigError(
                f"TCP check {config.get('name', 'unnamed')} must have a 'port'"
            )

        port = config["port"]
        if not isinstance(port, int) or port < 1 or port > 65535:
            raise CheckConfigError(
                f"TCP port must be an integer between 1 and 65535: {port}"
            )

    async def run(self) -> dict[str, Any]:
        """Execute the TCP connection check.

        `latency_ms` is the time the TCP connection took to open. Looking a host
        name up is not in it: `metrics.tcp.lookup_ms` holds that.

        Returns:
            A dictionary containing the check result
        """
        host = self.config["target"]
        port = self.config["port"]
        timeout = self.config.get("timeout", 2)
        ends = time.monotonic() + timeout - max(_RESULT_MARGIN_SECONDS, timeout / 20)
        retries = self.config.get("retries", 1)

        # Optional config parameters
        tls = self.config.get("tls") is True
        send_string = self.config.get("send_string")
        expect_string = self.config.get("expect_string")

        success = False
        latency_ms = None
        error = None
        error_type: CheckFailureKind | None = None
        response = None
        additional_data: dict[str, Any] = {}
        metrics: dict[str, Any] = {}

        # Try connecting with retries
        for _attempt in range(retries):
            try:
                # Get address info to handle both IPv4 and IPv6
                info, lookup_ms = await self._get_address_info(host, port)
                if lookup_ms is not None:
                    metrics.setdefault("tcp", {})["lookup_ms"] = lookup_ms
                if not info:
                    error = f"Could not resolve host: {host}"
                    error_type = CheckFailureKind.NAME_UNRESOLVED
                    continue

                address_family, socktype, proto, _, socket_address = info

                # SSRF: validate the exact resolved IP we're about to connect to
                # (pinned — no re-resolution gap) before opening the socket.
                assert_ip_allowed(socket_address[0])

                # Open connection
                start_time = self.start_timer()
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        host=socket_address[0],
                        port=socket_address[1],
                        family=address_family,
                        proto=proto,
                    ),
                    timeout=timeout,
                )

                elapsed_ms = self.stop_timer(start_time)
                measured = handshake_ms(writer)
                latency_ms = elapsed_ms if measured is None else measured
                additional_data["connect_latency_ms"] = latency_ms

                try:
                    if tls:
                        await self._finish_tls(writer, host, ends, metrics)
                    # If we need to send/receive data
                    if send_string or expect_string:
                        response, echo_latency = await self._test_echo(
                            reader, writer, send_string, expect_string, timeout
                        )
                        if echo_latency is not None:
                            additional_data["echo_latency_ms"] = echo_latency
                        if response is not None:
                            additional_data["response"] = response
                finally:
                    # Closed however the exchange went, a failed echo included.
                    # A target that reads nothing never takes what is still to be
                    # sent, and the close would wait on it: it is dropped then.
                    # With TLS its goodbye is sent and not waited on: many a server
                    # never answers it, and the wait can outlast the run's timeout.
                    writer.close()
                    try:
                        # swallowed-exceptions: the result is already decided, and
                        # the connection is dropped whatever its close said.
                        with contextlib.suppress(OSError):
                            async with asyncio.timeout(0 if tls else _CLOSE_SECONDS):
                                await writer.wait_closed()
                    finally:
                        writer.transport.abort()

                # If we get here, the check succeeded
                success = True
                break

            except LookupTimeoutError as e:
                # Named as the lookup it is, and not retried: a retry would wait
                # on the same slow lookup again.
                error = f"Could not resolve host: {host} ({e})"
                error_type = CheckFailureKind.NAME_UNRESOLVED
                break
            except NoProcessError as e:
                error = str(e)
                error_type = CheckFailureKind.AGENT_NO_PROCESS
                break
            except TimeoutError:
                error = f"Connection timed out after {timeout}s"
                error_type = CheckFailureKind.TIMEOUT_ERROR
                continue
            except HandshakeError as e:
                error = str(e)
                error_type = CheckFailureKind.TLS_ERROR
                continue
            except ConnectionRefusedError:
                error = "Connection refused"
                error_type = CheckFailureKind.CONNECTION_REFUSED
                continue
            except socket.gaierror as e:
                error = f"Address resolution error: {str(e)}"
                error_type = CheckFailureKind.NAME_UNRESOLVED
                continue
            except OSError as e:
                error = f"Socket error: {str(e)}"
                error_type = CheckFailureKind.CONNECTION_ERROR
                continue
            except SsrfBlockedError as e:
                error = f"Target blocked: {e}"
                error_type = CheckFailureKind.BLOCKED
                continue
            except EchoTestError as e:
                error = str(e)
                error_type = e.error_type
                continue
            # swallowed-exceptions: the failure is the check's result, sent to the
            # server; its traceback goes to DEBUG so a failure that recurs every
            # interval cannot flood the log.
            except Exception as e:
                logger.debug(
                    "TCP check hit an unexpected error",
                    exc_info=True,
                    extra={"check_name": self.name},
                )
                error = f"Unexpected error: {str(e)}"
                error_type = CheckFailureKind.UNKNOWN_ERROR
                continue

        if metrics:
            additional_data["metrics"] = metrics

        # Create the result
        return self.create_result(
            success=success,
            latency_ms=latency_ms,
            error=error,
            error_type=error_type,
            target_host=host,
            target_port=port,
            **additional_data,
        )

    async def _finish_tls(
        self,
        writer: asyncio.StreamWriter,
        host: str,
        ends: float,
        metrics: dict[str, Any],
    ) -> None:
        """Finish a TLS handshake on the open connection, asking for `host` by name
        unless it is an address, and note in `metrics` the certificate where an https
        check has its own.

        Raises:
            HandshakeError: The handshake failed, or did not finish before the run
                `ends` (a `time.monotonic()`, a little before the executor ends it).
        """
        begun = self.start_timer()
        try:
            async with asyncio.timeout(ends - time.monotonic()):
                await writer.start_tls(
                    _any_certificate(),
                    # The root's dot is no part of the name TLS asks for (RFC 6066).
                    server_hostname=None if is_address(host) else host.rstrip("."),
                )
        except TimeoutError:
            raise HandshakeError(
                "The port opened, and its TLS handshake did not finish in time"
            ) from None
        except ssl.SSLError as e:
            if e.reason in _NOT_TLS:
                raise HandshakeError(
                    "The port opened, and does not speak TLS"
                ) from None
            reason = (e.reason or "no reason given").replace("_", " ").lower()
            raise HandshakeError(f"The TLS handshake failed: {reason}") from None
        except OSError as e:
            raise HandshakeError(
                "The server closed the connection during the TLS handshake"
            ) from e
        tcp = metrics.setdefault("tcp", {})
        tcp["tls_ms"] = self.stop_timer(begun)
        session = writer.get_extra_info("ssl_object")
        tcp["tls_version"] = session.version()
        der_cert = session.getpeercert(binary_form=True)
        if not der_cert:
            return
        try:
            details = certificate_details(der_cert, host)
        except (ValueError, TypeError) as e:
            raise HandshakeError("The server's certificate could not be read") from e
        metrics["response"] = {"ssl_certificate": details}

    async def _get_address_info(
        self, host: str, port: int
    ) -> tuple[AddressInfo | None, float | None]:
        """Get socket address information.

        Args:
            host: The hostname or IP address
            port: The port number

        Returns:
            The first address info the SSRF policy allows, or None if resolution
            fails; and the milliseconds the lookup took, or None for an address,
            which is not looked up.

        Raises:
            SsrfBlockedError: It resolves, and every address is blocked.
        """
        try:
            # getaddrinfo, to support both IPv4 and IPv6. It blocks for a name
            # alone: an address is read where it is.
            lookup_ms: float | None = None
            if is_address(host):
                infos, _ = _timed_lookup(host, port)
            else:
                infos, lookup_ms = await run_blocking(_timed_lookup, host, port)
        except socket.gaierror, UnicodeError:
            # Unresolvable, or a name IDNA cannot encode (a label over 63).
            return None, None
        # Only IP addresses (an AF_INET/AF_INET6 sockaddr starts with its address).
        addressed = [
            (info, address) for info in infos if isinstance(address := info[4][0], str)
        ]
        for info, address in addressed:
            if ip_allowed(address):
                return info, lookup_ms
        if addressed:
            # Every address is blocked: refuse, naming the first.
            assert_ip_allowed(addressed[0][1])
        return None, lookup_ms

    async def _test_echo(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        send_string: str | None,
        expect_string: str | None,
        timeout: float,
    ) -> tuple[str | None, float | None]:
        """Test echo functionality by sending and receiving data.

        Args:
            reader: The stream reader
            writer: The stream writer
            send_string: The string to send, if any
            expect_string: The expected response string, if any
            timeout: Timeout in seconds

        Returns:
            A tuple of (response_string, latency_ms)
        """
        response = None
        latency = None

        if not send_string:
            return response, latency

        try:
            # Send data
            start_time = self.start_timer()
            writer.write(send_string.encode())
            await writer.drain()

            # Read response if expect_string is set
            if expect_string:
                response_data = await asyncio.wait_for(
                    reader.read(1024), timeout=timeout
                )
                response = response_data.decode("utf-8", errors="replace")
                latency = self.stop_timer(start_time)

                # Check if response matches expected
                if response and expect_string not in response:
                    raise EchoTestError(
                        "Response does not match expected string",
                        CheckFailureKind.CONTENT_MISMATCH,
                    )

        except EchoTestError as e:
            raise EchoTestError(f"Echo test failed: {e}", e.error_type) from None
        except TimeoutError:
            raise EchoTestError(
                "Timed out waiting for response", CheckFailureKind.TIMEOUT_ERROR
            ) from None
        except Exception as e:
            raise EchoTestError(
                f"Echo test failed: {str(e)}", CheckFailureKind.CONNECTION_ERROR
            ) from e

        return response, latency
