"""An OpenTelemetry collector and a LuxSwirl server of the tests' own, for an agent in a
process of its own: what each was sent."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

AGENT_ID = "0198c0de-0000-7000-8000-000000000001"


class Arrived(NamedTuple):
    """A span as the collector has it."""

    name: str
    trace_id: str
    span_id: str
    parent_id: str
    attributes: dict[str, Any]
    links: list[str]
    failed: bool


class Request(NamedTuple):
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


# What a server does with a request: a status and a body, or it answers by itself.
type Answer = Callable[[Request], tuple[int, bytes]]


class Listener:
    """A local HTTP server that keeps each request."""

    def __init__(self, answer: Answer) -> None:
        self.requests: list[Request] = []
        listener = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                request = Request(
                    self.command,
                    self.path,
                    {k.lower(): v for k, v in self.headers.items()},
                    self.rfile.read(length),
                )
                listener.requests.append(request)
                status, body = answer(request)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _any

            def log_message(self, *_: object) -> None:
                """Quiet."""

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def everything(self) -> bytes:
        return b"\n".join(repr(r[:3]).encode() + r.body for r in self.requests)


def spans(collector: Listener) -> list[Arrived]:
    return [
        Arrived(
            span.name,
            span.trace_id.hex(),
            span.span_id.hex(),
            span.parent_span_id.hex(),
            {
                pair.key: getattr(pair.value, pair.value.WhichOneof("value"))
                for pair in span.attributes
            },
            [link.trace_id.hex() for link in span.links],
            span.status.code == 2,
        )
        for request in collector.requests
        if request.path == "/v1/traces"
        for resource in ExportTraceServiceRequest.FromString(
            request.body
        ).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]


def luxswirl(
    checks: list[dict[str, Any]], *, key: str, secret: str
) -> Callable[[Request], tuple[int, bytes]]:
    """A server that admits the agent and hands it `checks`."""

    def answer(request: Request) -> tuple[int, bytes]:
        path = request.path.partition("?")[0]
        data: dict[str, Any] = {}
        status = 200
        if path.endswith("/register"):
            status = 201
            data = {
                "agent_id": AGENT_ID,
                "recovery_secret": secret,
                "status": "pending",
                "message": "",
            }
        elif path.endswith("/recover-key"):
            data = {"api_key": key, "message": ""}
        elif path.endswith("/heartbeat"):
            data = {
                "approval_status": "active",
                "config_version": "1",
                "heartbeat_interval": 1,
                "report_interval": 1,
                "check_sync_interval": 3600,
                "block_private_networks": False,
                "jobs": [],
            }
        elif path.endswith("/checks"):
            data = {"checks": checks, "block_private_networks": False}
        return status, json.dumps({"data": data}).encode()

    return answer


class Agent:
    """A running agent."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self.output: list[str] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.output.append(line.decode(errors="replace"))

    def close(self) -> None:
        self._reader.join(5)
        if self.process.stdout is not None:
            self.process.stdout.close()

    @property
    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.output if line.startswith("{")]

    def about_the_collector(self) -> list[dict[str, Any]]:
        return [
            line
            for line in self.lines
            if "collector" in str(line.get("message")).lower()
            or str(line.get("logger")).startswith("opentelemetry")
        ]

    def wait_until(self, true: Callable[[], object], seconds: float = 40) -> None:
        ends = time.monotonic() + seconds
        while not true():
            assert self.process.poll() is None, "".join(self.output)[-5000:]
            assert time.monotonic() < ends, "".join(self.output)[-5000:]
            time.sleep(0.05)

    def stop(self) -> float:
        """SIGTERM, as Docker sends it; the seconds the stop took."""
        began = time.monotonic()
        self.process.send_signal(signal.SIGTERM)
        self.process.wait(30)
        took = time.monotonic() - began
        self._reader.join(5)
        return took


@contextmanager
def running(tmp_path: Path, server: Listener, **environment: str) -> Iterator[Agent]:
    """`python -m app.main`, reporting to `server`, its files under `tmp_path`."""
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "reports").mkdir(exist_ok=True)
    config = tmp_path / "agent.json"
    config.write_text(
        json.dumps(
            {
                "server_url": server.url,
                "auth_key": environment.pop("AUTH_KEY"),
                "report_interval": 1,
                "heartbeat_interval": 1,
                "report_storage_path": str(tmp_path / "reports"),
            }
        )
    )
    env = {n: v for n, v in os.environ.items() if not n.startswith("OTEL_")}
    env |= {
        "LOG_FORMAT": "json",
        "HOME": str(tmp_path),
        "AGENT_TEST_DATA": str(tmp_path / "data"),
        **environment,
    }
    process = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("_agent_process.py")),
            "--config",
            str(config),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    agent = Agent(process)
    try:
        yield agent
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        agent.close()
