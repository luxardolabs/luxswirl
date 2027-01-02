"""The real server, sending to a collector: what leaves it, and what never does.

The process is `python -m app.main` with the environment an operator gives it. The test
reports a failing check as an agent does and calls it as strangers do, each value it must
keep to itself planted, then looks for them in every byte the collector was sent.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple
from uuid import UUID

import httpx
import pytest
from _server import Server, free_port, running
from app.core.datetime_utils import utc_now
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.collector import Collector
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.heartbeats import bearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

# In every value that must not leave.
PLANT = "pl4nted"
TRACE, RUN = "c" * 32, "d" * 16
STRANGER = "e" * 32


async def _until(true: Callable[[], object], seconds: float = 20) -> None:
    for _ in range(int(seconds * 10)):
        if true():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"not within {seconds} s")


class Hook:
    """The endpoint the alert's webhook posts to."""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.port = 0


@pytest.fixture
def hook() -> Iterator[Hook]:
    hook = Hook()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hook.requests.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            """Quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    hook.port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield hook
    server.shutdown()
    server.server_close()


class Seeded(NamedTuple):
    agent_id: str
    key: str
    check_id: str


async def _seed(maker: async_sessionmaker[AsyncSession], port: int) -> Seeded:
    """An approved agent with its key, a check and an alert that posts to `port`."""
    async with maker() as db:
        await SettingsCoreService.ensure_default_settings(db)
        await SettingsCoreService.set_setting(
            db, "security.block_private_networks", False
        )
        await RegistrationKeyCoreService.create_key(
            db, RegistrationKeyCreate(name=f"{PLANT}-key"), created_by="tests"
        )
        agent = make_agent(approval_status="pending", agent_name="edge-01")
        db.add(agent)
        await db.flush()
        _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
        check = make_check(
            agent_id=agent.id,
            display_name="Shop",
            check_type="http",
            target=f"https://user:{PLANT}@shop.example.test:8443/{PLANT}?t={PLANT}",
        )
        alert = make_alert(
            name=f"{PLANT} alert",
            trigger_type="status_change",
            trigger_config={"on_status": ["error"], "consecutive_failures": 1},
        )
        provider = make_notification_provider(
            provider_type="webhook",
            config={
                "post_url": f"http://127.0.0.1:{port}/{PLANT}/hook?key={PLANT}",
                "additional_headers": json.dumps({"X-Key": PLANT}),
            },
        )
        db.add_all([check, alert, provider])
        await db.flush()
        db.add(make_alert_check_mapping(alert_id=alert.id, check_id=check.id))
        db.add(
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            )
        )
        await db.commit()
        return Seeded(str(agent.id), key, str(check.id))


def _report(seeded: Seeded, **result: Any) -> dict[str, Any]:
    return {
        "agent_id": seeded.agent_id,
        "checks": [
            {
                "timestamp": (utc_now() - timedelta(seconds=2)).isoformat(),
                "success": False,
                "check_id": seeded.check_id,
                "display_name": "Shop",
                "check_type": "http",
                "target": f"https://user:{PLANT}@shop.example.test:8443/{PLANT}",
                "error": f"HTTP 500: {PLANT}",
                "response_data": f"<html>{PLANT}</html>",
                "metrics": {"note": PLANT},
                "traceparent": f"00-{TRACE}-{RUN}-01",
                **result,
            }
        ],
    }


def _sending_to(url: str, **more: str) -> dict[str, str]:
    return {
        "OTEL_EXPORTER_OTLP_ENDPOINT": url,
        "OTEL_BSP_SCHEDULE_DELAY": "200",
        "OTEL_METRIC_EXPORT_INTERVAL": "1000",
        **more,
    }


async def _strangers(server: Server, seeded: Seeded) -> None:
    """Every kind of request, each with something that must stay here."""
    planted = {
        "User-Agent": PLANT,
        "Referer": f"https://{PLANT}.example/",
        "Cookie": f"luxswirl_session={PLANT}; other={PLANT}",
        "X-Forwarded-For": "203.0.113.99",
        "X-Request-ID": PLANT,
        "traceparent": f"00-{STRANGER}-{'f' * 16}-01",
        "tracestate": f"{PLANT}=1",
        "baggage": f"user={PLANT}",
    }
    async with httpx.AsyncClient(base_url=server.url, headers=planted) as client:
        await client.get(f"/{PLANT}/nothing?{PLANT}=1&token={PLANT}")
        await client.get(f"/x%3F{PLANT}=1")
        await client.get(f"/checks/{PLANT}?search={PLANT}")
        await client.get("/login", headers={"Host": f"{PLANT}.example"})
        await client.post(
            "/login", data={"username": f"{PLANT}@example.test", "password": PLANT}
        )
        await client.request(PLANT.upper(), "/login")
        await client.request("PROPFIND", f"/{PLANT}")
        await client.get("/static/css/app.css")
        await client.get("/health")
        for path in ("/api/v1/admin/checks", "/api/v1/admin/me", f"/api/v1/{PLANT}"):
            await client.get(path, headers={"Authorization": f"Bearer lsw_{PLANT}"})
        await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer lsw_{PLANT}"},
            json={"jsonrpc": "2.0", "method": PLANT, "id": PLANT},
        )
        await client.post(
            "/api/v1/agent/reports",
            headers={"Authorization": f"Bearer {PLANT}"},
            json=_report(seeded),
        )
        await client.post(f"/api/v1/ping/luxswirl_hb_{PLANT}", content=PLANT)


async def test_the_story_arrives_and_nothing_private_does(
    worker_db: async_sessionmaker[AsyncSession], collector: Collector, hook: Hook
) -> None:
    seeded = await _seed(worker_db, hook.port)
    async with running(
        **_sending_to(collector.url, OTEL_EXPORTER_OTLP_HEADERS="x-team=blue")
    ) as server:
        collector.clear()
        async with httpx.AsyncClient(
            base_url=server.url, headers={"Authorization": f"Bearer {seeded.key}"}
        ) as agent:
            answer = await agent.post("/api/v1/agent/reports", json=_report(seeded))
            assert answer.status_code == 202, answer.text
            assert answer.json()["data"]["results_processed"] == 1
        await _until(lambda: hook.requests)
        await _strangers(server, seeded)
        await _until(lambda: collector.metric_requests)
        took = await server.stop()
    assert took < 9, took

    names = [span.name for span in collector.spans if span.trace_id == TRACE]
    assert names.count("NotificationDeliveryCoreService.deliver") == 1, names
    assert {"AlertDecisionCoreService.queue", "AlertDecisionCoreService.decide"} <= {
        *names
    }
    # The statements of a decision are steps of it; the workers' polls are no trace.
    assert any(name.startswith(("SELECT", "INSERT")) for name in names)
    # Nor is what they call each second: a trace begins with a request, or a job.
    alone = {
        span.name for span in collector.spans if not span.parent_id and span.kind != 2
    }
    assert alone <= {"SchedulerCoreService.run_job"}
    # Each service method on the way is a step, and says by id what it was asked about.
    assert "AlertEvaluationCoreService.evaluate_check_result" in names
    asked = [
        value
        for span in collector.spans
        for key, value in span.attributes.items()
        if key in ("agent_id", "check_id", "alert_id", "provider_id")
    ]
    assert asked
    assert all(str(UUID(value)) == value for value in asked)
    [posted] = [
        span for span in collector.spans if span.kind == 3 and span.name == "POST"
    ]
    assert posted.trace_id == TRACE
    # Where it went is the operator's own business.
    assert posted.attributes.keys() <= {"http.method", "http.status_code"}
    assert "traceparent" not in hook.requests[0]
    assert "baggage" not in hook.requests[0]

    # What must not have left, in any form it was given.
    sent = collector.everything
    for private in (PLANT, "pl4nted".upper(), "203.0.113.99", seeded.key, "/hook"):
        found = sent.find(private.encode())
        assert found < 0, sent[max(0, found - 200) : found + 60]
    for secret in ("SECURITY__FIELD_ENCRYPTION_KEY", "POSTGRES_PASSWORD"):
        if value := os.environ.get(secret):
            assert value.encode() not in sent
    assert b"luxswirl_test:" not in sent
    assert b"Plain-Words-9317-Admin" not in sent
    # A stranger's request is filed under no trace it names, but on the agent protocol.
    joined = [span for span in collector.spans if span.trace_id == STRANGER]
    assert {span.attributes.get("http.route") for span in joined if span.kind == 2} == {
        "/api/v1/agent/reports"
    }
    # No value in a statement.
    statements = [
        str(span.attributes["db.statement"])
        for span in collector.spans
        if "db.statement" in span.attributes
    ]
    assert statements
    assert not [text for text in statements if "'" in text.replace("'?'", "")]
    # A probe and a file are no story.
    routes = {span.attributes.get("http.route") for span in collector.spans}
    assert "/api/v1/agent/reports" in routes
    assert not {"/health", "/health/ready"} & routes


async def test_the_call_that_says_the_server_is_alive_shows_no_address(
    worker_db: async_sessionmaker[AsyncSession], collector: Collector, hook: Hook
) -> None:
    """The address is a credential: a trace says that a request was made, and how it went."""
    await _seed(worker_db, hook.port)
    async with worker_db() as db:
        admin = await bearer(db, "admin")
        await db.commit()
    gone = free_port()
    async with running(**_sending_to(collector.url)) as server:
        collector.clear()
        async with httpx.AsyncClient(base_url=server.url, headers=admin) as client:
            at = "/api/v1/admin/alerting/outside-watch"
            went = []
            for port in (hook.port, gone):
                url = f"http://127.0.0.1:{port}/{PLANT}/alive?key={PLANT}"
                saved = await client.put(at, json={"url": url})
                assert saved.status_code == 200, saved.text
                called = await client.post(f"{at}/call")
                went.append(called.json()["data"]["success"])
            await client.get("/api/v1/admin/alerting")
        await server.stop()
    assert went == [True, False]
    assert "traceparent" not in hook.requests[0]
    calls = [span for span in collector.spans if span.kind == 3 and span.name == "POST"]
    assert len(calls) == 2
    for call in calls:
        assert call.attributes.keys() <= {
            "http.method",
            "http.status_code",
            "error.type",
        }
    sent = collector.everything
    for private in (PLANT, "/alive", f":{gone}", admin["Authorization"][7:]):
        found = sent.find(private.encode())
        assert found < 0, sent[max(0, found - 200) : found + 60]


async def test_a_request_that_follows_another_is_a_trace_of_its_own(
    worker_db: async_sessionmaker[AsyncSession], collector: Collector, hook: Hook
) -> None:
    """The server begins a connection's next request from inside the one before, when
    both came in one piece or the first was longer than its buffer."""
    seeded = await _seed(worker_db, hook.port)
    async with running(
        **_sending_to(collector.url, OTEL_METRICS_EXPORTER="none")
    ) as server:
        collector.clear()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        long = _report(seeded, response_data="x" * 60_000)
        long["checks"] *= 8
        body = json.dumps(long).encode()
        report = (
            b"POST /api/v1/agent/reports HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Authorization: Bearer " + seeded.key.encode() + b"\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        short = b"GET /api HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        writer.write((report + short + short) * 2)
        await writer.drain()
        answered = b""
        while answered.count(b"HTTP/1.1 ") < 6:
            answered += await asyncio.wait_for(reader.read(65536), 20)
        writer.close()
        await writer.wait_closed()
        await server.stop()
    requests = [span for span in collector.spans if span.attributes.get("http.route")]
    assert len(requests) == 6
    assert len({span.trace_id for span in requests}) == 6
    assert {span.parent_id for span in requests} == {""}


async def test_a_line_logged_in_a_request_names_its_trace(
    worker_db: async_sessionmaker[AsyncSession], collector: Collector, hook: Hook
) -> None:
    seeded = await _seed(worker_db, hook.port)
    async with running(
        **_sending_to(
            collector.url,
            LOG_MODULE_LEVELS='{"luxswirl.services.check_result": "INFO"}',
        )
    ) as server:
        async with httpx.AsyncClient(
            base_url=server.url,
            headers={
                "Authorization": f"Bearer {seeded.key}",
                "traceparent": f"00-{'9' * 32}-{'8' * 16}-01",
            },
        ) as agent:
            await agent.post("/api/v1/agent/reports", json=_report(seeded))
        await _until(lambda: server.said("Processed report from agent"))
        await server.stop()
    [line] = server.said("Processed report from agent")
    assert line["trace_id"] == "9" * 32
    assert re.fullmatch(r"[0-9a-f]{16}", line["span_id"])


async def test_off_nothing_is_sent_stored_or_said(
    worker_db: async_sessionmaker[AsyncSession], collector: Collector, hook: Hook
) -> None:
    seeded = await _seed(worker_db, hook.port)
    async with running() as server:
        collector.clear()
        async with httpx.AsyncClient(
            base_url=server.url, headers={"Authorization": f"Bearer {seeded.key}"}
        ) as agent:
            await agent.post("/api/v1/agent/reports", json=_report(seeded))
        await _until(lambda: hook.requests)
        await server.stop()
    assert collector.bodies == []
    worried = [
        line
        for line in server.lines
        if line["level"] in ("WARNING", "ERROR")
        and re.search("telemetry|trac|collector", str(line).lower())
    ]
    assert worried == []


def _down(_: Hook) -> tuple[str, Callable[[], None]]:
    return f"http://127.0.0.1:{free_port()}", lambda: None


def _answering(respond: Callable[[Any], None]) -> Callable[[Hook], Any]:
    """A collector that answers each request by `respond`."""

    def start(_: Hook) -> tuple[str, Callable[[], None]]:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    respond(self)
                except OSError:
                    self.close_connection = True

            def log_message(self, *_: object) -> None:
                """Quiet."""

        listening = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        listening.daemon_threads = True
        threading.Thread(target=listening.serve_forever, daemon=True).start()

        def close() -> None:
            listening.shutdown()
            listening.server_close()

        return f"http://127.0.0.1:{listening.server_address[1]}", close

    return start


def _hangs(_: Any) -> None:
    threading.Event().wait(60)


def _refuses(handler: Any) -> None:
    handler.send_response(503)
    handler.end_headers()


def _talks_without_end(handler: Any) -> None:
    handler.send_response(200)
    handler.end_headers()
    while True:
        handler.wfile.write(b"rubbish " * 8192)


@pytest.mark.parametrize(
    "collector_of",
    [
        pytest.param(_down, id="down"),
        pytest.param(_answering(_hangs), id="hangs"),
        pytest.param(_answering(_refuses), id="refuses"),
        pytest.param(_answering(_talks_without_end), id="talks-without-end"),
    ],
)
async def test_a_collector_that_is_no_help_costs_nothing(
    worker_db: async_sessionmaker[AsyncSession],
    hook: Hook,
    collector_of: Callable[[Hook], tuple[str, Callable[[], None]]],
) -> None:
    """The report is answered, the alert sent, the log quiet and the stop in time."""
    seeded = await _seed(worker_db, hook.port)
    url, done = collector_of(hook)
    try:
        async with running(**_sending_to(url)) as server:
            async with httpx.AsyncClient(
                base_url=server.url, headers={"Authorization": f"Bearer {seeded.key}"}
            ) as agent:
                loop = asyncio.get_running_loop()
                began = loop.time()
                answer = await agent.post("/api/v1/agent/reports", json=_report(seeded))
                assert answer.status_code == 202
                await _until(lambda: hook.requests, 10)
                assert loop.time() - began < 8
                slowest = 0.0
                for _ in range(100):
                    asked = loop.time()
                    await agent.get("/api")
                    slowest = max(slowest, loop.time() - asked)
                    await asyncio.sleep(0.05)
                assert slowest < 2
            took = await server.stop()
    finally:
        done()
    assert took < 9, took
    about = [
        line
        for line in server.lines
        if "collector" in str(line.get("message")).lower()
        or str(line.get("logger")).startswith("opentelemetry")
        or "tracing" in str(line.get("message"))
    ]
    # One for the traces, one for the metrics, what was configured, the stop's own.
    assert len(about) <= 6, about
