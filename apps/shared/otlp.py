"""How LuxSwirl talks to an OpenTelemetry collector: at arm's length.

The OpenTelemetry exporters send from a thread of their own, retry within their timeout
and drop what does not fit their queue. Two things they do not do, and this does:

- They read a collector's whole answer, however long, and look at none of it.
  `CollectorSession` reads the start of one, so an address that answers without end costs
  neither memory nor the exporter's thread.
- They log each failed try, every second or two for as long as a collector is down.
  `CollectorSession` says once that the collector takes nothing and why, once more an hour,
  and when it takes something again; `quiet_exporters` keeps the exporters' own lines back.

A line names the collector by scheme, host and port: its address may carry a credential.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from functools import partial
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import requests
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

_EXPORTER_LOGGERS = (
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.proto.http.metric_exporter",
    "opentelemetry.sdk._shared_internal",
)
# What the exporters say of a failed try, which `CollectorSession` says once.
_SAID_ONCE = ("Transient error", "Failed to export", "Shutdown in progress")


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port is not None else ""
    except ValueError:
        return "?"
    return f"{parts.scheme}://{host}{port}"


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

    def request(self, *args: Any, **options: Any) -> requests.Response:
        """One request, its answer's body read no further than `_READ_AT_MOST`."""
        deadline = time.monotonic() + (options.get("timeout") or _TIMEOUT_SECONDS)
        url = str(options.get("url") or "")
        try:
            response = super().request(*args, **{**options, "stream": True})
        except Exception as error:
            self._note(url, type(error).__name__)
            raise
        self._read_the_start(response, deadline)
        # A redirect is not followed, so what was sent is nowhere.
        taken = 200 <= response.status_code < 300
        self._note(url, None if taken else f"HTTP {response.status_code}")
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


class _SaidEnough(logging.Filter):
    """Drops what the exporters say of a failed try, and says anything else once an
    hour (a full queue is told of at every span)."""

    def __init__(self) -> None:
        super().__init__()
        self._said: dict[str, float] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        template = str(record.msg)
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
