"""How LuxSwirl talks to an OpenTelemetry collector: at arm's length.

The OpenTelemetry exporters send from a thread of their own, retry within their timeout
and drop what does not fit their queue. What they do not do, and this does:

- They read a collector's whole answer, however long and however slow, and look at none
  of it. `CollectorSession` reads the start of one and gives a try its timeout in all, so
  an address that answers without end costs neither memory nor the exporter's thread.
- They log each failed try, every second or two for as long as a collector is down.
  `CollectorSession` says once that the collector takes nothing and why, once more an hour,
  and when it takes something again; `quiet_exporters` keeps the exporters' own lines back.
- They log a header they cannot read whole, the collector's key in it. Said without it.
- They raise on a setting they refuse, as the app starts. `refused_settings_said` has it
  start without traces.

A line names the collector by scheme, host and port: its address may carry a credential.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from functools import cache, partial
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import requests
import requests.adapters
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

from .logger import get_logger
from .tracing import MAX_STATEMENT

logger = get_logger("luxswirl.telemetry")

# How much of an answer is read: enough for a collector's own, so its connection is
# used again.
_READ_AT_MOST = 65_536
_READ_CHUNK = 8_192
# How long a collector that still takes nothing is not spoken of again.
_SAY_AGAIN_SECONDS = 3600.0
# The exporters' own timeout, when a request comes without one.
_TIMEOUT_SECONDS = 10.0
# The longest one try takes, whatever the timeout says: OpenTelemetry counts it in
# milliseconds and its Python exporter in seconds, so 10000 is easily written.
_LONGEST_TRY_SECONDS = 60.0
# What a try has past its timeout to say itself that it ran out.
_GRACE_SECONDS = 0.5

# Where the exporters say which header they cannot read, with its value.
_HEADERS_LOGGER = "opentelemetry.util.re"

_EXPORTER_LOGGERS = (
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.proto.http.metric_exporter",
    "opentelemetry.sdk._shared_internal",
    _HEADERS_LOGGER,
    # Its lines hold the whole address, and only the exporters use it.
    "urllib3.connection",
    "urllib3.connectionpool",
)
# What the exporters say of a failed try, which `CollectorSession` says once.
_SAID_ONCE = (
    "Transient error",
    "Failed to export",
    "Shutdown in progress",
    "Failed to parse headers",
)


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port is not None else ""
    except ValueError:
        return "?"
    return f"{parts.scheme}://{host}{port}"


class _Connections(requests.adapters.HTTPAdapter):
    """`requests`' own adapter, which knows the connection it opened last: the one its
    session's request is on, since a session sends one at a time."""

    def __init__(self) -> None:
        super().__init__()
        self._last: Any = None

    def get_connection_with_tls_context(self, *args: Any, **options: Any) -> Any:
        pool: Any = super().get_connection_with_tls_context(*args, **options)
        kept = vars(pool)
        if "ConnectionCls" not in kept:
            opens = pool.ConnectionCls

            def opened(*args: Any, **options: Any) -> Any:
                self._last = opens(*args, **options)
                return self._last

            kept["ConnectionCls"] = opened
        return pool

    def cut(self) -> None:
        """End the connection opened last, and with it whatever waits on it."""
        held = getattr(self._last, "sock", None)
        if held is not None:
            # swallowed-exceptions: it has ended by itself.
            with suppress(OSError):
                held.shutdown(socket.SHUT_RDWR)


class CollectorSession(requests.Session):
    """The HTTP session one exporter sends by."""

    def __init__(self, signal: str) -> None:
        """
        Args:
            signal: What it sends, for the log: `traces` or `metrics`
        """
        super().__init__()
        self._signal = signal
        self._lock = threading.Lock()
        self._failed = 0
        self._said_at: float | None = None
        self._told = False
        # A try that outlived its time, until it ends: one at most.
        self._left_behind: threading.Thread | None = None
        self._connections = _Connections()
        self.mount("http://", self._connections)
        self.mount("https://", self._connections)

    def request(self, *args: Any, **options: Any) -> requests.Response:
        """One request, its answer's body read no further than `_READ_AT_MOST`, over
        within its timeout.

        `requests` counts its timeout from each byte, so an answer that comes a byte at
        a time never runs out of it. The request is made in a thread of its own, whose
        connection is cut once its time is up; until it ends, nothing more is sent.

        Raises:
            requests.exceptions.ReadTimeout: No answer within the timeout.
        """
        seconds = min(options.get("timeout") or _TIMEOUT_SECONDS, _LONGEST_TRY_SECONDS)
        url = str(options.get("url") or "")
        answer: Future[requests.Response] = Future()

        def ask() -> None:
            try:
                answer.set_result(
                    self._ask(*args, **{**options, "timeout": seconds, "stream": True})
                )
            except Exception as error:
                answer.set_exception(error)

        try:
            if self._left_behind is not None and self._left_behind.is_alive():
                raise requests.exceptions.ReadTimeout("the last try is not over")
            asking = threading.Thread(target=ask, name="otlp-request", daemon=True)
            asking.start()
            asking.join(seconds + _GRACE_SECONDS)
            if not answer.done():
                self._left_behind = asking
                self._connections.cut()
                raise requests.exceptions.ReadTimeout("no answer in time")
            response = answer.result()
        except Exception as error:
            self._note(url, type(error).__name__)
            raise
        # A redirect is not followed, so what was sent is nowhere.
        taken = 200 <= response.status_code < 300
        self._note(url, None if taken else f"HTTP {response.status_code}")
        return response

    def _ask(self, *args: Any, **options: Any) -> requests.Response:
        """The request itself, in its thread."""
        deadline = time.monotonic() + options["timeout"]
        response = super().request(*args, **options)
        self._read_the_start(response, deadline)
        return response

    @staticmethod
    def _read_the_start(response: requests.Response, deadline: float) -> None:
        """Read a short answer to its end, which frees its connection for the next
        request, and drop the connection of any other."""
        left = _READ_AT_MOST
        # swallowed-exceptions: the status has said what became of what was sent.
        try:
            while left > 0 and time.monotonic() < deadline:
                chunk = response.raw.read1(min(left, _READ_CHUNK), decode_content=False)
                if not chunk:
                    return
                left -= len(chunk)
        except Exception as error:
            logger.debug(
                "A collector's answer could not be read",
                extra={"error_type": type(error).__name__},
            )
        response.close()

    def _note(self, url: str, failure: str | None) -> None:
        """Say that the collector takes nothing, or takes something again."""
        now = time.monotonic()
        with self._lock:
            if failure is None:
                failed, self._failed = self._failed, 0
                told, self._told = self._told, False
                if not told:
                    return
            else:
                self._failed += 1
                failed = self._failed
                if (
                    self._said_at is not None
                    and now - self._said_at < _SAY_AGAIN_SECONDS
                ):
                    return
                self._said_at, self._told = now, True
        if failure is None:
            logger.info(
                "The OpenTelemetry collector takes what is sent",
                extra={
                    "signal": self._signal,
                    "collector": _origin(url),
                    "failed_tries": failed,
                },
            )
        else:
            logger.warning(
                "The OpenTelemetry collector takes nothing: what does not fit the "
                "queue meanwhile is dropped",
                extra={
                    "signal": self._signal,
                    "collector": _origin(url),
                    "failed_tries": failed,
                    "reason": failure,
                },
            )


@cache
def _say_a_header_is_unreadable() -> None:
    """Once, and without it: what is wrong with it may be all of the collector's key."""
    logger.warning(
        "OTEL_EXPORTER_OTLP_HEADERS holds a header that cannot be read, which is not "
        "sent: write name=value,name=value, without quotes"
    )


class _SaidEnough(logging.Filter):
    """Drops what the exporters say of a failed try, and says anything else once an
    hour (a full queue is told of at every span)."""

    def __init__(self) -> None:
        super().__init__()
        self._said: dict[str, float] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        template = str(record.msg)
        if record.name == _HEADERS_LOGGER:
            _say_a_header_is_unreadable()
            return False
        if template.startswith(_SAID_ONCE):
            return False
        now = time.monotonic()
        last = self._said.get(template)
        if last is not None and now - last < _SAY_AGAIN_SECONDS:
            return False
        self._said[template] = now
        return True


def quiet_exporters() -> None:
    """Keep the exporters' own lines back; once per process."""
    for name in _EXPORTER_LOGGERS:
        exporter = logging.getLogger(name)
        if not any(isinstance(each, _SaidEnough) for each in exporter.filters):
            exporter.addFilter(_SaidEnough())


def bound_exporter(telemetry: ModuleType) -> None:
    """Bound what `telemetry.configure_tracing` sets up; call it before that.

    It sends by a `CollectorSession`: the module is the fleet's and builds its exporter
    itself, with no way to be given a session, so the exporter it names is given one here.
    And a waiting span holds no longer text than a sent one keeps: a report's one
    statement inserts thousands of rows, and is as long.
    """
    os.environ.setdefault("OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT", str(MAX_STATEMENT))
    vars(telemetry)["OTLPSpanExporter"] = partial(
        OTLPSpanExporter, session=CollectorSession("traces")
    )
    quiet_exporters()


@contextmanager
def refused_settings_said(signal: str) -> Iterator[None]:
    """Set up the export of `signal` inside this: OpenTelemetry raises on a setting it
    refuses (a queue smaller than a batch), and no such setting is worth a server that
    does not start, or an agent that checks nothing. It goes on without, and says so."""
    # swallowed-exceptions: said at ERROR, with the setting named; the app runs without.
    try:
        yield
    except ValueError as error:
        logger.exception(
            "OpenTelemetry refuses an OTEL_ setting: nothing is sent",
            extra={"signal": signal, "error_type": type(error).__name__},
        )
