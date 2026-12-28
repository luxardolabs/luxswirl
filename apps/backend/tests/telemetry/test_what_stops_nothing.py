"""What stops nothing: a setting OpenTelemetry refuses, a request nobody would write, an
answer without end, a database that goes away."""

from __future__ import annotations

import asyncio
import os
import resource
import signal
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from _server import running
from app.core.otlp_metrics import MetricsExport
from app.shared.otlp import CollectorSession
from fixtures.collector import Collector
from opentelemetry import environment_variables
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk import environment_variables as sdk_environment_variables
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from prometheus_client import CollectorRegistry, Gauge
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_server_process import (
    PLANT,
    Hook,
    _answering,
    _report,
    _seed,
    _sending_to,
    _until,
    hook,
)
from test_what_a_caller_and_a_setting_leave import _token

__all__ = ["hook"]
pytestmark = pytest.mark.integration
type Maker = async_sessionmaker[AsyncSession]


# ---------------------------------------------------------------- settings


@pytest.mark.parametrize("sending", [True, False], ids=["sending", "off"])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "64", id="control"),
        pytest.param("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "", id="count-blank"),
        pytest.param("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "-1", id="count-minus-one"),
        pytest.param("OTEL_PYTHON_EXCLUDED_URLS", "*/health", id="excluded-glob"),
        pytest.param("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "*", id="fastapi-glob"),
        pytest.param("OTEL_PYTHON_HTTPX_EXCLUDED_URLS", "*", id="httpx-glob"),
    ],
)
async def test_a_setting_does_not_stop_the_server(
    worker_db: Maker, collector: Collector, name: str, value: str, sending: bool
) -> None:
    env = _sending_to(collector.url) if sending else {}
    async with running(**{name: value}, **env) as server:
        await server.stop()


# What says whether anything is sent, and where.
SENT_AT_ALL = ("_ENDPOINT", "_PROTOCOL", "_EXPORTER", "_DISABLED")


def _all_set_to(value: str) -> dict[str, str]:
    """Every setting OpenTelemetry names, and those its instrumentations build."""
    names = {
        name
        for module in (environment_variables, sdk_environment_variables)
        for name in vars(module).values()
        if isinstance(name, str) and name.startswith("OTEL_")
    }
    assert len(names) > 50
    names |= {
        f"OTEL_PYTHON_{each}{kind}"
        for each in ("", "ASGI_", "FASTAPI_", "HTTPX_", "SQLALCHEMY_")
        for kind in ("EXCLUDED_URLS", "TRACED_REQUEST_ATTRS", "EXCLUDE_SPANS")
    }
    return {name: value for name in names if not name.endswith(SENT_AT_ALL)}


@pytest.mark.parametrize("sending", [True, False], ids=["sending", "off"])
@pytest.mark.parametrize("value", ["-1", "*", ""], ids=["minus-one", "star", "blank"])
async def test_no_setting_there_is_stops_the_server(
    worker_db: Maker, collector: Collector, value: str, sending: bool
) -> None:
    env = _sending_to(collector.url) if sending else {}
    async with running(**{**env, **_all_set_to(value)}) as server:
        await server.stop()


# ---------------------------------------------------------------- a visitor

TARGETS = {
    "control": b"GET /api?x=1",
    "control utf-8": "GET /api?x=caf\u00e9".encode(),
    "latin-1 query": "GET /api?x=caf\u00e9".encode("latin-1"),
    "latin-1 login": b"GET /login?next=\xe9",
    "latin-1 health": b"GET /health?x=\xe9",
    "latin-1 path": b"GET /caf\xe9",
    "escaped": b"GET /api?x=%FF%ED%A0%80",
    "escaped path": b"GET /%FF%ED%A0%80",
    "star": b"OPTIONS *",
    "bracket": b"GET /[x?]=[",
    "slashes": b"GET //[x/y",
    "absolute": b"GET http://[::1/x",
    "absolute2": b"GET http://127.0.0.1/api",
    "semicolon": b"GET /api;x=1?&&==%",
}


async def _answers(env: dict[str, str]) -> tuple[dict[str, bytes], list[str]]:
    got = {}
    async with running(**env) as server:
        for name, target in TARGETS.items():
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            writer.write(
                target + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            answer = await asyncio.wait_for(reader.read(), 20)
            got[name] = answer.split(b"\r\n")[0]
            writer.close()
        await server.stop()
    return got, [str(x)[-700:] for x in server.lines if x.get("level") == "ERROR"]


async def test_an_odd_target_is_answered_as_without_tracing(
    worker_db: Maker, collector: Collector
) -> None:
    off, _ = await _answers({})
    on, errors = await _answers(
        _sending_to(collector.url, OTEL_METRICS_EXPORTER="none")
    )
    assert b" 200 " in off["control"], off
    differ = {name: (off[name], on[name]) for name in TARGETS if off[name] != on[name]}
    assert not differ, (differ, errors[:1])


# ---------------------------------------------------------------- the collector


def _endless(status: bytes, location: bytes) -> tuple[socket.socket, list[int]]:
    listening = socket.create_server(("127.0.0.1", 0))
    sent = [0]

    def one(connection: socket.socket) -> None:
        try:
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 " + status + b"\r\n" + location + b"\r\n")
            block = b"x" * 1_048_576
            while True:
                connection.sendall(block)
                sent[0] += len(block)
        except OSError:
            connection.close()

    def serve() -> None:
        while True:
            try:
                connection, _ = listening.accept()
            except OSError:
                return
            threading.Thread(target=one, args=(connection,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return listening, sent


@pytest.mark.parametrize(
    ("status", "location"),
    [
        pytest.param(b"200 OK", b"", id="control-200"),
        pytest.param(b"500 X", b"", id="control-500"),
        pytest.param(b"302 Found", b"Location: /login\r\n", id="redirect"),
    ],
)
def test_an_answer_without_end_is_not_kept(status: bytes, location: bytes) -> None:
    span = TracerProvider().get_tracer("t").start_span("s")
    span.end()
    assert isinstance(span, ReadableSpan)
    listening, sent = _endless(status, location)
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    exporter = OTLPSpanExporter(
        endpoint=f"http://127.0.0.1:{listening.getsockname()[1]}/v1/traces",
        session=CollectorSession("traces"),
        timeout=2,
    )
    exporter.export([span])
    listening.close()
    grown = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) // 1024
    assert grown < 64, f"{grown} MiB held of {sent[0] // 1_048_576} MiB sent in 2 s"


def _redirects_at_length(handler: Any) -> None:
    """300 MiB, then silence: a bounded stand-in for one without end."""
    handler.wfile.write(b"HTTP/1.1 302 Found\r\nLocation: /login\r\n\r\n")
    for _ in range(300):
        handler.wfile.write(b"x" * 1_048_576)
    time.sleep(20)


async def test_a_redirect_at_length_costs_the_server_no_memory(
    worker_db: Maker, hook: Hook
) -> None:
    def peak(pid: int) -> int:
        status = Path(f"/proc/{pid}/status").read_text()
        return int(status.split("VmHWM:")[1].split()[0]) // 1024

    url, done = _answering(_redirects_at_length)(hook)
    try:
        async with running(**_sending_to(url, OTEL_METRICS_EXPORTER="none")) as server:
            before = peak(server.process.pid)
            async with httpx.AsyncClient(base_url=server.url) as client:
                await client.get("/api")
            await asyncio.sleep(5)
            after = peak(server.process.pid)
            await server.stop()
    finally:
        done()
    assert after - before < 64, f"the server's peak went from {before} to {after} MiB"


def test_many_series_do_not_hold_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    registry = CollectorRegistry()
    labels = ["agent", "check", "type", "target"]
    for each in range(8):
        gauge = Gauge(f"g{each}", "g", labels, registry=registry)
        for check in range(2000):
            gauge.labels("a", f"c{check}", "http", "https://h").set(1)
    export = MetricsExport(version="1", environment="t")
    took = []
    for _ in range(5):
        families = list(registry.collect())
        began = time.monotonic()
        export.metrics_data(families, time.time_ns())
        took.append(time.monotonic() - began)
    # The best of them is what the work itself takes: a collection of the whole test
    # process's garbage, or a busy machine, can fall into any one.
    assert min(took) < 0.25, f"{min(took):.2f} s for 16,000 figures"


def _drips(handler: Any) -> None:
    handler.wfile.write(b"HTTP/1.1 200 OK\r\nX-A: ")
    while True:
        handler.wfile.write(b"a")
        time.sleep(0.2)


async def test_a_stop_while_a_try_hangs(worker_db: Maker, hook: Hook) -> None:
    seeded = await _seed(worker_db, hook.port)
    url, done = _answering(_drips)(hook)
    try:
        async with running(
            **_sending_to(url, OTEL_EXPORTER_OTLP_TIMEOUT="60")
        ) as server:
            async with httpx.AsyncClient(
                base_url=server.url, headers={"Authorization": f"Bearer {seeded.key}"}
            ) as agent:
                await agent.post("/api/v1/agent/reports", json=_report(seeded))
            await _until(lambda: hook.requests)
            await asyncio.sleep(3)
            took = await server.stop()
    finally:
        done()
    assert took < 9, took
    assert server.process.returncode in (0, -signal.SIGTERM), server.process.returncode
    assert "Fatal" not in "".join(server.raw)


# ---------------------------------------------------------------- the database


async def test_the_metrics_come_back_with_the_database(
    worker_db: Maker, collector: Collector, hook: Hook
) -> None:
    real = make_url(os.environ["DATABASE__URL"])
    links: set[asyncio.StreamWriter] = set()

    async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while data := await r.read(65536):
                w.write(data)
                await w.drain()
        except OSError:
            pass
        finally:
            w.close()

    async def link(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        r2, w2 = await asyncio.open_connection(real.host, real.port or 5432)
        links.update((w, w2))
        await asyncio.gather(pipe(r, w2), pipe(r2, w))

    front = await asyncio.start_server(link, "127.0.0.1", 0)
    port = front.sockets[0].getsockname()[1]
    through = real.set(host="127.0.0.1", port=port).render_as_string(False)
    async with running(**_sending_to(collector.url, DATABASE__URL=through)) as server:
        await _until(lambda: collector.metric_requests)
        front.close()
        for each in links:
            each.transport.abort()
        links.clear()
        await asyncio.sleep(6)
        during = len(server.said("Metrics export pass failed"))
        collector.clear()
        front = await asyncio.start_server(link, "127.0.0.1", port)
        await _until(lambda: collector.metric_requests, 40)
        took = await server.stop()
        front.close()
        for each in links:
            each.transport.abort()
    assert during and took < 9


async def test_a_request_the_database_cuts(
    worker_db: Maker, collector: Collector, hook: Hook
) -> None:
    seeded = await _seed(worker_db, hook.port)
    token = await _token(worker_db, "admin")
    head = {"Authorization": f"Bearer {token}"}
    path = f"/api/v1/admin/checks/{seeded.check_id}"
    async with running(
        **_sending_to(collector.url, OTEL_METRICS_EXPORTER="none")
    ) as server:
        collector.clear()
        async with (
            worker_db() as db,
            httpx.AsyncClient(base_url=server.url, headers=head, timeout=30) as api,
        ):
            await db.execute(
                text("SELECT id FROM checks WHERE id = :id FOR UPDATE"),
                {"id": seeded.check_id},
            )
            cut = await api.patch(path, json={"description": PLANT})
            with pytest.raises(httpx.ReadTimeout):
                await api.patch(path, json={"description": PLANT}, timeout=1)
            await db.rollback()
            after = await api.patch(path, json={"description": PLANT})
        await asyncio.sleep(3)
        await server.stop()
    assert after.status_code == 200
    assert cut.status_code in (409, 503, 504, 500)
    assert PLANT.encode() not in collector.everything
