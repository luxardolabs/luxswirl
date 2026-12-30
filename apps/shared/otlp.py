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
from collections import deque
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from functools import cache, partial
from http.cookiejar import DefaultCookiePolicy
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import requests
import requests.adapters

from .logger import get_logger
from .otel_settings import LONGEST_TRY_SECONDS

logger = get_logger("luxswirl.telemetry")

# How much of an answer is read: enough for a collector's own, so its connection is
# used again.
_READ_AT_MOST = 65_536
_READ_CHUNK = 8_192
# How long a collector that still takes nothing is not spoken of again.
_SAY_AGAIN_SECONDS = 3600.0
# How many lines one that comes and goes may cost in that time.
_MOST_LINES = 6
# The exporters' own timeout, when a request comes without one.
_TIMEOUT_SECONDS = 10.0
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
        self._socket: Any = None

    def get_connection_with_tls_context(self, *args: Any, **options: Any) -> Any:
        pool: Any = super().get_connection_with_tls_context(*args, **options)
        kept = vars(pool)
        if "ConnectionCls" not in kept:
            opens = pool.ConnectionCls

            def opened(*args: Any, **options: Any) -> Any:
                connection = opens(*args, **options)
                connects = connection.connect

                def connect() -> None:
                    self._last, self._socket = connection, None
                    connects()
                    # Kept here: the connection lets go of it as the body of its last
                    # answer begins, and goes on reading.
                    self._socket = connection.sock

                vars(connection)["connect"] = connect
                return connection

            kept["ConnectionCls"] = opened
        return pool

    def cut(self) -> None:
        """End the connection opened last, and with it whatever waits on it."""
        # While it still connects (a TLS greeting that never ends), it has its own.
        held = self._socket or getattr(self._last, "sock", None)
        # A TLS connection inside another's (a proxy's) wraps the socket.
        held = getattr(held, "socket", held)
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
        # When each line of the last hour was said, and whether the last said it is down.
        self._said: deque[float] = deque(maxlen=_MOST_LINES)
        self._said_down = False
        # A try that outlived its time, until it ends: one at most.
        self._left_behind: threading.Thread | None = None
        # What a collector asks to have sent back is its own affair: kept, it would
        # grow with each answer.
        self.cookies.set_policy(DefaultCookiePolicy(allowed_domains=()))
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
        seconds = min(options.get("timeout") or _TIMEOUT_SECONDS, LONGEST_TRY_SECONDS)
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

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        """None: no redirect is followed, and `requests` reads the whole answer that
        asks for one to prepare the request it would make next."""
        return None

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
        """Say that the collector takes nothing, once an hour while it lasts, or takes
        something again. One that comes and goes is told of each time, until it has cost
        `_MOST_LINES` in an hour: what is said last is then behind by an hour at most."""
        now = time.monotonic()
        down = failure is not None
        with self._lock:
            self._failed += down
            failed = self._failed
            if not down:
                self._failed = 0
            hour_ago = now - _SAY_AGAIN_SECONDS
            if down == self._said_down and not (
                down and self._said and self._said[-1] < hour_ago
            ):
                return
            if len(self._said) == _MOST_LINES and self._said[0] >= hour_ago:
                return
            self._said.append(now)
            self._said_down = down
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
    """Have `telemetry.configure_tracing` send by a `CollectorSession`; call it before
    that. The module is the fleet's and makes its exporter's session itself, which reads
    no more than an answer's start but gives a try no time in all: one whose headers come
    a byte at a time would hold the exporter's thread, and nothing more be sent or said."""
    if "_collector_session" not in vars(telemetry):
        raise AttributeError("app.core.telemetry makes its session by another name")
    vars(telemetry)["_collector_session"] = partial(CollectorSession, "traces")
    quiet_exporters()


@contextmanager
def refused_settings_said(signal: str) -> Iterator[None]:
    """Set up the export of `signal` inside this: OpenTelemetry raises on a setting it
    refuses (a queue smaller than a batch), and no such setting is worth a server that
    does not start, or an agent that checks nothing. It goes on without, and says so."""
    # swallowed-exceptions: said at ERROR, with the settings given; the app runs without.
    refused: ValueError | None = None
    try:
        yield
    except ValueError as error:
        refused = error
    if refused is not None:
        logger.error(
            "OpenTelemetry refuses an OTEL_ setting: nothing is sent",
            extra={
                "signal": signal,
                "error_type": type(refused).__name__,
                # Which are set, by name: a value can be part of a collector's address,
                # and so can the refusal's own text.
                "settings_given": sorted(
                    name for name in os.environ if name.startswith("OTEL_")
                ),
            },
        )
