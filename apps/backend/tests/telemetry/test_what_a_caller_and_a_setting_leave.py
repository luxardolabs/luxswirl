"""What a signed-in caller's work leaves in the traces, and what an
operator's honest mistake in an OTEL_ setting does to the server."""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from typing import Any

import httpx
import pytest
from _server import running
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.collector import Collector
from fixtures.factories import make_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_server_process import (
    PLANT,
    Hook,
    Seeded,
    _answering,
    _report,
    _seed,
    _sending_to,
    _until,
    hook,
)

__all__ = ["hook"]
pytestmark = pytest.mark.integration


async def _token(maker: async_sessionmaker[AsyncSession], role: str) -> str:
    async with maker() as db:
        user = make_user(username=f"{PLANT}-{role}", role=role)
        db.add(user)
        await db.flush()
        _, token = await ApiTokenCoreService.create_token(
            db, user.id, ApiTokenCreate(name=f"{PLANT} token", scopes=["*"])
        )
        await db.commit()
        return token


async def _work(url: str, token: str, seeded: Seeded, port: int) -> Counter[str]:
    """What an admin does, each request with something that must stay here."""
    answered: Counter[str] = Counter()
    head = {
        "Authorization": f"Bearer {token}",
        "User-Agent": PLANT,
        "X-Custom": PLANT,
        "Accept": "application/json, text/event-stream",
    }
    async with httpx.AsyncClient(base_url=url, headers=head, timeout=30) as api:

        async def ask(method: str, path: str, body: Any = None) -> httpx.Response:
            got = await api.request(method, path, json=body)
            answered[f"{method} {path.split('?')[0]} {got.status_code}"] += 1
            return got

        admin = "/api/v1/admin"
        check = {
            "display_name": "Plain",
            "agent_id": seeded.agent_id,
            "check_type": "http",
            "target": f"https://u:{PLANT}@h.example.test/{PLANT}",
            "description": PLANT,
            "tags": [PLANT],
        }
        made = await ask("POST", f"{admin}/checks", check)
        await ask("POST", f"{admin}/checks", check)
        await ask(
            "POST",
            f"{admin}/checks",
            {
                **check,
                "display_name": "Db",
                "check_type": "postgres",
                "target": f"postgresql://u:{PLANT}@h/{PLANT}",
                "connection_string": f"postgresql://u:{PLANT}@h/{PLANT}",
                "query": f"SELECT '{PLANT}'",
            },
        )
        await ask(
            "POST",
            f"{admin}/checks",
            {
                **check,
                "display_name": "Script",
                "check_type": "synthetic",
                "script_code": f"x = '{PLANT}'",
            },
        )
        await ask("POST", f"{admin}/checks", {**check, "agent_id": PLANT})
        await ask("POST", f"{admin}/checks", {PLANT: PLANT})
        own = made.json()["data"]["id"]
        await ask("PATCH", f"{admin}/checks/{own}", {"description": f"'{PLANT}'--"})
        await ask("GET", f"{admin}/checks?search={PLANT}&tag={PLANT}")
        await ask("GET", f"{admin}/checks/{seeded.check_id}/results")
        await ask("GET", f"{admin}/checks/{PLANT}")
        await ask("POST", f"{admin}/checks/test", check)
        await ask("POST", f"{admin}/checks/{own}/run", {})
        await ask(
            "POST",
            f"{admin}/agents/{seeded.agent_id}/checks/import",
            {"checks": [{"name": PLANT, "check_type": PLANT}, {PLANT: PLANT}]},
        )
        await ask(
            "POST",
            f"{admin}/agents/{seeded.agent_id}/checks/import",
            {
                "checks": [
                    {
                        "name": "In",
                        "check_type": "http",
                        "target": f"https://{PLANT}.example.test/{PLANT}",
                        "tags": [PLANT],
                    }
                ]
            },
        )
        await ask("GET", f"{admin}/agents/{seeded.agent_id}/checks/export")
        provider = await ask(
            "POST",
            f"{admin}/notification-providers",
            {
                "provider_type": "webhook",
                "friendly_name": PLANT,
                "config": {
                    "post_url": f"http://127.0.0.1:{port}/{PLANT}/hook?{PLANT}={PLANT}",
                    "additional_headers": json.dumps({"X-K": PLANT}),
                },
            },
        )
        pid = provider.json()["data"]["id"]
        await ask("POST", f"{admin}/notification-providers/{pid}/test")
        gone = await ask(
            "POST",
            f"{admin}/notification-providers",
            {
                "provider_type": "webhook",
                "friendly_name": f"{PLANT}2",
                "config": {"post_url": f"http://{PLANT}.invalid:1/{PLANT}"},
            },
        )
        await ask(
            "POST",
            f"{admin}/notification-providers/{gone.json()['data']['id']}/test",
        )
        beat = await ask(
            "POST",
            f"{admin}/heartbeats",
            {
                "display_name": "Beat",
                "tags": [PLANT],
                "period_seconds": 300,
                "grace_seconds": 60,
            },
        )
        found = re.search(r"luxswirl_hb_[\w-]+", beat.text)
        if found:
            path = f"/api/v1/ping/{found[0]}"
            got = await api.post(f"{path}/fail", content=f"password={PLANT}")
            answered[f"POST ping/fail {got.status_code}"] += 1
        await ask(
            "POST",
            f"{admin}/jobs",
            {
                "job_type": "network_scan",
                "agent_id": seeded.agent_id,
                "params": {"subnet": "10.77.66.0/28"},
            },
        )
        await ask("POST", f"{admin}/registration-keys", {"name": f"{PLANT}-r"})
        await ask(
            "POST",
            f"{admin}/checks/bulk/modify",
            {"check_ids": [own], "add_tags": [PLANT]},
        )
        # The database refuses this one, quoting the row.
        refused = await ask(
            "PATCH", f"{admin}/checks/{own}", {"description": f"refuse {PLANT}"}
        )
        answered[f"refused by the database: {refused.status_code}"] += 1
        await ask("PUT", f"{admin}/settings/{PLANT}", {"value": PLANT})
        await ask("POST", f"{admin}/scheduler/jobs/check_heartbeats/run")
        await ask("POST", f"{admin}/scheduler/jobs/job_purge/run")
        await ask(
            "POST",
            f"{admin}/users",
            {"username": f"{PLANT}u", "password": f"Long-{PLANT}-9317-Words"},
        )
        for name, arguments in (
            ("list_checks", {"search": PLANT}),
            ("create_check", {**check, "display_name": "Mcp"}),
            (PLANT, {PLANT: PLANT}),
            ("get_check", {"check_id": PLANT}),
        ):
            await ask(
                "POST",
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
    return answered


@pytest.mark.parametrize(
    "more",
    [
        pytest.param({}, id="plain"),
        pytest.param(
            {
                "OTEL_SEMCONV_STABILITY_OPT_IN": "http/dup,database/dup",
                "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST": ".*",
                "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE": ".*",
                "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": ".*",
                "OTEL_PYTHON_INSTRUMENTATION_HTTP_CAPTURE_ALL_METHODS": "true",
            },
            id="everything-captured",
        ),
    ],
)
async def test_an_admins_work_leaves_nothing_private(
    worker_db: async_sessionmaker[AsyncSession],
    collector: Collector,
    hook: Hook,
    more: dict[str, str],
) -> None:
    seeded = await _seed(worker_db, hook.port)
    token = await _token(worker_db, "admin")
    async with worker_db() as db:
        await db.execute(
            text("UPDATE agents SET features = ARRAY['check-runs']::varchar[]")
        )
        await db.execute(
            text(
                "CREATE FUNCTION refuse_plant() RETURNS trigger AS $$ BEGIN "
                "IF NEW.description LIKE 'refuse%' THEN RAISE EXCEPTION "
                "'no %', NEW.description; END IF; RETURN NEW; END $$ "
                "LANGUAGE plpgsql"
            )
        )
        await db.execute(
            text(
                "CREATE TRIGGER refuse_plant BEFORE UPDATE ON checks FOR EACH ROW "
                "EXECUTE FUNCTION refuse_plant()"
            )
        )
        await db.commit()
    try:
        await _an_admin(worker_db, collector, hook, seeded, token, more)
    finally:
        async with worker_db() as db:
            await db.execute(text("DROP TRIGGER refuse_plant ON checks"))
            await db.execute(text("DROP FUNCTION refuse_plant()"))
            await db.commit()


async def _an_admin(
    worker_db: async_sessionmaker[AsyncSession],
    collector: Collector,
    hook: Hook,
    seeded: Seeded,
    token: str,
    more: dict[str, str],
) -> None:
    async with running(
        **_sending_to(collector.url, OTEL_METRICS_EXPORTER="none", **more)
    ) as server:
        collector.clear()
        await _work(server.url, token, seeded, hook.port)
        async with httpx.AsyncClient(base_url=server.url) as agent:
            await agent.post(
                "/api/v1/agent/reports",
                json=_report(seeded, success=False),
                headers={"Authorization": f"Bearer {seeded.key}"},
            )
        await _until(lambda: hook.requests)
        await asyncio.sleep(3)
        await server.stop()
    assert collector.spans
    sent = collector.everything
    for private in (PLANT, PLANT.upper(), "10.77.66", token, "/hook", "luxswirl_hb_"):
        found = sent.find(private.encode())
        assert found < 0, sent[max(0, found - 300) : found + 80]


async def _starts(hook: Hook, collector: Collector, **more: str) -> list[str]:
    async with running(**_sending_to(collector.url, **more)) as server:
        await asyncio.sleep(1)
        await server.stop()
    return server.raw


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param("x-team=pl4nted", id="control-well-written"),
        pytest.param("x-honeycomb-team: pl4nted", id="a-colon"),
        pytest.param('api-key="pl4nted"', id="quoted"),
    ],
)
async def test_a_collectors_key_is_not_written_to_the_log(
    worker_db: async_sessionmaker[AsyncSession],
    collector: Collector,
    hook: Hook,
    headers: str,
) -> None:
    raw = await _starts(hook, collector, OTEL_EXPORTER_OTLP_HEADERS=headers)
    said = [line[:700] for line in raw if PLANT in line]
    assert said == []


@pytest.mark.parametrize("size", ["4096", "256"])
async def test_a_smaller_queue_does_not_stop_the_server(
    worker_db: async_sessionmaker[AsyncSession],
    collector: Collector,
    hook: Hook,
    size: str,
) -> None:
    """`running` raises with the server's output when it does not come up."""
    await _starts(hook, collector, OTEL_BSP_MAX_QUEUE_SIZE=size)


async def test_grpc_asked_for_is_refused_aloud_for_the_metrics_too(
    worker_db: async_sessionmaker[AsyncSession], collector: Collector, hook: Hook
) -> None:
    """The other protocol: the metrics are off too, and the log says which."""
    collector.clear()
    raw = await _starts(hook, collector, OTEL_EXPORTER_OTLP_PROTOCOL="grpc")
    said = [line[:400] for line in raw if "OTEL_EXPORTER_OTLP_PROTOCOL" in line]
    assert collector.bodies == []
    assert any("etrics" in line for line in said), said


def _malformed(handler: Any) -> None:
    handler.wfile.write(
        b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nrubbish line\r\nX: y\r\n\r\n"
    )
    handler.close_connection = True


async def test_a_collector_with_malformed_headers_is_not_logged_each_time(
    worker_db: async_sessionmaker[AsyncSession], hook: Hook
) -> None:
    url, done = _answering(_malformed)(hook)
    try:
        async with running(**_sending_to(f"{url}/{PLANT}")) as server:
            async with httpx.AsyncClient(base_url=server.url) as client:
                for _ in range(50):
                    await client.get("/api")
                    await asyncio.sleep(0.1)
            await server.stop()
    finally:
        done()
    said = [line[:500] for line in server.raw if "Failed to parse headers" in line]
    assert len(said) <= 2, (len(said), said[0])
