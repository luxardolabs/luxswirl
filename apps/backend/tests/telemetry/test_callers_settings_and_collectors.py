"""What a caller, an operator's setting and a collector make of the traces."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import httpx
import pytest
from _server import Server, running
from app.core.datetime_utils import utc_now
from app.services.core.auth_core_service import AuthCoreService
from app.shared.otlp import CollectorSession
from fixtures.collector import Collector
from fixtures.factories import make_user
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_server_process import (
    PLANT,
    Hook,
    Seeded,
    _report,
    _seed,
    _sending_to,
    _until,
    hook,
)

__all__ = ["hook"]
pytestmark = pytest.mark.integration

type Maker = async_sessionmaker[AsyncSession]

# ------------------------------------------------------------------ an operator's setting


@pytest.mark.parametrize("sending", [True, False], ids=["sending", "off"])
@pytest.mark.parametrize("named", ["tracecontext,baggage", "b3"])
async def test_a_propagator_that_is_not_installed_does_not_stop_the_server(
    worker_db: Maker, collector: Collector, named: str, sending: bool
) -> None:
    env = _sending_to(collector.url) if sending else {}
    async with running(OTEL_PROPAGATORS=named, **env) as server:
        await server.stop()


@pytest.mark.parametrize("named", ["tracecontext,baggage", "b3"])
@pytest.mark.parametrize(
    "command",
    [
        ["-m", "app.cli", "--help"],
        ["-m", "alembic", "-c", "alembic.ini", "heads"],
    ],
    ids=["cli", "alembic"],
)
async def test_nor_the_commands(named: str, command: list[str]) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *command,
        env={**os.environ, "OTEL_PROPAGATORS": named},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await process.communicate()
    assert process.returncode == 0, out.decode()[-1500:]


@pytest.mark.parametrize("pattern", ["x-team", "*"])
async def test_a_header_pattern_mistyped_answers_every_request(
    worker_db: Maker, collector: Collector, pattern: str
) -> None:
    async with running(
        **_sending_to(
            collector.url,
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST=pattern,
        )
    ) as server:
        async with httpx.AsyncClient(base_url=server.url) as client:
            assert (await client.get("/login")).status_code in (200, 307)
        await server.stop()


# ------------------------------------------------------------------ a caller's odd bytes


async def _raw(server: Server, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(request)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(), 20)
    writer.close()
    return answer.split(b"\r\n")[0]


@pytest.mark.parametrize("sending", [False, True], ids=["off", "sending"])
async def test_odd_bytes_are_answered_as_with_no_tracing(
    worker_db: Maker, collector: Collector, sending: bool
) -> None:
    env = _sending_to(collector.url, OTEL_METRICS_EXPORTER="none") if sending else {}
    async with running(**env) as server:
        end = b"Host: 127.0.0.1\r\nConnection: close\r\nContent-Length: 0\r\n"
        got = {
            "control": await _raw(server, b"GET /api HTTP/1.1\r\n" + end + b"\r\n"),
            "user agent": await _raw(
                server,
                b"GET /api HTTP/1.1\r\n" + end + b"User-Agent: \xff\\x\r\n\r\n",
            ),
            "any other": await _raw(
                server, b"GET /api HTTP/1.1\r\n" + end + b"X-Any: \xff\\N\r\n\r\n"
            ),
        }
        await server.stop()
    wrong = {k: v for k, v in got.items() if b" 200 " not in v}
    errors = [str(line)[:300] for line in server.lines if line.get("level") == "ERROR"]
    assert not wrong, (wrong, len(errors), errors[:1])


# ------------------------------------------------------------------ alerts, on and off


HOSTILE: list[Any] = [
    f"00-{'c' * 32}-{'d' * 16}-00",
    f"00-{'C' * 32}-{'d' * 16}-01",
    "00-" + "0" * 32 + "-" + "0" * 16 + "-01",
    "x" * 100_000,
    7,
    {"a": [1]},
    f"00-{'c' * 32}-{'d' * 16}-01\n",
    None,
    f"00-{'c' * 32}-{'d' * 16}-01",
]


async def _story(maker: Maker, hook: Hook, env: dict[str, str]) -> Any:
    seeded = await _seed(maker, hook.port)
    said = []
    async with running(**env) as server:
        async with httpx.AsyncClient(
            base_url=server.url,
            headers={
                "Authorization": f"Bearer {seeded.key}",
                "traceparent": f"00-{'e' * 32}-{'f' * 16}-01",
            },
            timeout=30,
        ) as agent:
            start = utc_now() - timedelta(seconds=60)
            for number, hostile in enumerate(HOSTILE):
                body = _report(
                    seeded,
                    success=number % 3 == 2,
                    error=None if number % 3 == 2 else "HTTP 500",
                    traceparent=hostile,
                    timestamp=(start + timedelta(seconds=5 * number)).isoformat(),
                )
                answer = await agent.post("/api/v1/agent/reports", json=body)
                said.append(
                    (answer.status_code, answer.json()["data"]["results_failed"])
                )
                await asyncio.sleep(1.5)
        await asyncio.sleep(3)
        await server.stop()
    async with maker() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT status, reached, check_success "
                    "FROM notification_logs n ORDER BY decision_seq"
                )
            )
        ).all()
        kept = (
            await db.execute(
                text(
                    "SELECT count(*) FROM notification_logs WHERE traceparent IS NOT NULL"
                )
            )
        ).scalar()
    return (said, [tuple(row) for row in rows], len(hook.requests)), kept


SAID: dict[bool, Any] = {}


@pytest.mark.xdist_group("alerts-on-and-off")
@pytest.mark.parametrize("sending", [False, True], ids=["off", "sending"])
async def test_the_same_alerts_on_and_off(
    worker_db: Maker, collector: Collector, hook: Hook, sending: bool
) -> None:
    env = _sending_to(collector.url) if sending else {}
    SAID[sending], kept = await _story(worker_db, hook, env)
    assert bool(kept) is sending
    answered, rows, posted = SAID[sending]
    assert answered == [(202, 0)] * len(HOSTILE)
    # Three outages told and their three recoveries, in turn, whatever is traced.
    assert [row[:2] for row in rows] == [("sent", True)] * 6
    states = [row[2] for row in rows]
    assert states == states[:2] * 3, states
    assert states[:2] == [False, True], states
    assert posted == 6


# ------------------------------------------------------------------ web sessions, metrics


async def test_a_browsers_work_and_the_metrics_leave_nothing_private(
    worker_db: Maker, collector: Collector, hook: Hook
) -> None:
    seeded: Seeded = await _seed(worker_db, hook.port)
    async with worker_db() as db:
        db.add(
            make_user(
                username=f"{PLANT}user",
                password_hash=AuthCoreService.hash_password(f"{PLANT}-Pass-93"),
            )
        )
        await db.commit()
    answered = {}
    async with running(**_sending_to(collector.url)) as server:
        collector.clear()
        async with httpx.AsyncClient(
            base_url=server.url,
            headers={"Origin": server.url, "HX-Request": "true"},
            timeout=30,
        ) as web:
            async with httpx.AsyncClient(
                base_url=server.url, headers={"Authorization": f"Bearer {seeded.key}"}
            ) as agent:
                await agent.post("/api/v1/agent/reports", json=_report(seeded))
            got = await web.post(
                "/login",
                data={"username": f"{PLANT}user", "password": f"{PLANT}-Pass-93"},
            )
            session = [cookie.value for cookie in web.cookies.jar if cookie.value]
            assert session, got.text[:500]
            web.headers["Cookie"] = "; ".join(
                f"{cookie.name}={cookie.value}" for cookie in web.cookies.jar
            )
            for path in (
                f"/dashboard?search={PLANT}&tag={PLANT}",
                f"/check/{seeded.check_id}",
                f"/check/{PLANT}",
                f"/checks/{seeded.check_id}/edit-form",
                f"/agents?search={PLANT}",
                "/settings/notifications",
                "/settings/alerts",
                "/profile",
                f"/{PLANT}/",
            ):
                answered[path] = (await web.get(path)).status_code
            form = {
                "agent_id": seeded.agent_id,
                "urls": f"http://{PLANT}.invalid/{PLANT}\nhttp://127.0.0.1:{hook.port}/{PLANT}",
                "bulk_urls": f"http://127.0.0.1:{hook.port}/{PLANT}?k={PLANT}",
                "check_type": "http",
            }
            for path in ("/checks/bulk-preview", "/checks", "/change-password"):
                answered[f"POST {path}"] = (await web.post(path, data=form)).status_code
        await _until(lambda: collector.metric_requests)
        await asyncio.sleep(3)
        await server.stop()
    assert answered["/settings/alerts"] == 200, answered
    assert answered["POST /checks/bulk-preview"] == 200, answered
    names = {
        metric.name
        for sent in collector.metric_requests
        for resource in sent.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    assert "luxswirl_check_success" in names, names
    # The pages' own steps are among what is looked through.
    steps = {span.name.partition(".")[0] for span in collector.spans}
    assert {"StatusViewService", "AgentsViewService", "AuthCoreService"} <= steps
    sent_bytes = collector.everything
    for private in (PLANT, PLANT.upper(), *session):
        found = sent_bytes.find(private.encode())
        assert found < 0, (private, sent_bytes[max(0, found - 200) : found + 60])


# ------------------------------------------------------------------ the collector


class _Ill:
    """A collector that answers by `ill` until it is `well`."""

    def __init__(self, ill: Callable[[socket.socket, int], None]) -> None:
        self.ill, self.well, self.took = ill, False, 0
        self.longest_head = 0
        self.listening = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listening.getsockname()[1]}/v1/traces"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.listening.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(connection,), daemon=True).start()

    def _one(self, connection: socket.socket) -> None:
        try:
            with connection, connection.makefile("rb") as read:
                while line := read.readline():
                    head, length = len(line), 0
                    while (line := read.readline()) not in (b"\r\n", b""):
                        head += len(line)
                        if line.lower().startswith(b"content-length:"):
                            length = int(line.split(b":")[1])
                    read.read(length)
                    self.longest_head = max(self.longest_head, head)
                    self.took += 1
                    if self.well:
                        connection.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
                        )
                    else:
                        self.ill(connection, self.took)
        except OSError:
            return


@contextmanager
def _collector_that(ill: Callable[[socket.socket, int], None]) -> Iterator[_Ill]:
    collector = _Ill(ill)
    try:
        yield collector
    finally:
        collector.listening.close()


@pytest.fixture
def span() -> ReadableSpan:
    made = TracerProvider().get_tracer("t").start_span("s")
    made.end()
    assert isinstance(made, ReadableSpan)
    return made


@pytest.mark.parametrize("closing", [False, True], ids=["kept-alive", "closing"])
def test_sending_resumes_after_an_answer_that_drips_a_chunks_size(
    span: ReadableSpan, closing: bool
) -> None:
    """`Connection: close` has http.client let go of the socket as the body begins,
    so there is nothing left on the connection to cut."""

    def drip(connection: socket.socket, _: int) -> None:
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
            + (b"Connection: close\r\n" if closing else b"")
            + b"\r\n"
        )
        while True:
            connection.sendall(b"0")
            time.sleep(0.2)

    with _collector_that(drip) as collector:
        exporter = OTLPSpanExporter(
            endpoint=collector.url, session=CollectorSession("traces"), timeout=1
        )
        exporter.export([span])
        collector.well = True
        before = collector.took
        ends = time.monotonic() + 15
        while collector.took == before and time.monotonic() < ends:
            exporter.export([span])
            time.sleep(0.5)
        assert collector.took > before, "well for 15 s, and sent nothing"


def test_a_collectors_cookies_are_not_kept(span: ReadableSpan) -> None:
    def cookies(connection: socket.socket, number: int) -> None:
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n"
            + b"".join(
                b"Set-Cookie: k%d_%d=%s\r\n" % (number, each, b"v" * 4000)
                for each in range(20)
            )
            + b"\r\n"
        )

    with _collector_that(cookies) as collector:
        exporter = OTLPSpanExporter(
            endpoint=collector.url, session=CollectorSession("traces"), timeout=5
        )
        for _ in range(20):
            exporter.export([span])
        assert collector.longest_head < 8192, collector.longest_head


def test_the_logs_last_word_is_true(
    span: ReadableSpan, caplog: pytest.LogCaptureFixture
) -> None:
    """Down, back, and down again for good, within the hour."""

    def refuse(connection: socket.socket, _: int) -> None:
        connection.sendall(b"HTTP/1.1 500 X\r\nContent-Length: 0\r\n\r\n")

    with _collector_that(refuse) as collector, caplog.at_level("INFO"):
        exporter = OTLPSpanExporter(
            endpoint=collector.url, session=CollectorSession("traces"), timeout=1
        )
        exporter.export([span])
        collector.well = True
        exporter.export([span])
        collector.well = False
        for _ in range(20):
            exporter.export([span])
    said = [r.getMessage() for r in caplog.records if r.name == "luxswirl.telemetry"]
    assert "takes nothing" in said[-1], said
