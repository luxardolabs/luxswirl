"""The server answers an agent's request that it is busy, a 503 with its own code and a
Retry-After, while another write holds the agent. An agent takes it for a passing
trouble: it keeps what it sent, its key and its checks, and sends it again.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.agent import core as core_module
from app.agent import http_client
from app.agent.core import LuxSwirlAgent
from app.agent.credentials import AgentCredentials
from app.agent.job_processor import JobProcessor
from app.agent.reporter import Reporter
from app.checks.tcp import TCPCheck
from app.shared.jobs.base import BaseJob

pytestmark = pytest.mark.unit

SERVER_URL = "https://server.example"
SECRET = "luxswirl_rs_" + "ef" * 32
CHECK = {
    "id": str(uuid4()),
    "display_name": "db-probe",
    "check_type": "tcp",
    "target": "10.0.0.5:5432",
    "interval_seconds": 60,
    "enabled": True,
}


def _busy() -> httpx.Response:
    return httpx.Response(
        503,
        json={
            "error": "AGENT_BUSY",
            "message": "This agent is being changed by another request, so nothing "
            "was taken. Send it again.",
            "errors": [],
            "request_id": "r1",
        },
        headers={"Retry-After": "1"},
    )


class _Server:
    """One that is busy, or not; what it was sent."""

    def __init__(self) -> None:
        self.is_busy = False
        self.asked: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/agent")
        self.asked.append((path, dict(request.headers)))
        if self.is_busy:
            return _busy()
        if path == "/checks":
            return httpx.Response(
                200, json={"data": {"checks": [CHECK], "config_version": "v1"}}
            )
        return httpx.Response(
            200,
            json={"data": {"approval_status": "active", "agent_key_accepted": True}},
        )


async def _until(server: _Server, path: str, times: int) -> None:
    async with asyncio.timeout(30):
        while sum(asked == path for asked, _ in server.asked) < times:
            await asyncio.sleep(0.005)


async def test_a_heartbeat_and_a_fetch_keep_the_key_and_the_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kept = tmp_path / "agent_credentials.json"
    agent_id = uuid4()
    AgentCredentials(str(kept)).save(agent_id, "luxswirl_ak_own", SECRET)
    monkeypatch.setattr(
        core_module, "AgentCredentials", lambda: AgentCredentials(str(kept))
    )
    before = kept.read_bytes()
    server = _Server()
    monkeypatch.setattr(
        http_client,
        "_server_client",
        httpx.AsyncClient(transport=httpx.MockTransport(server)),
    )
    agent = LuxSwirlAgent(
        {
            "server_url": SERVER_URL,
            "auth_key": "luxswirl_rk_shared",
            "report_storage_path": str(tmp_path / "reports"),
            "checks_cache_file": str(tmp_path / "checks_cache.json"),
            "resource_monitoring_enabled": False,
            "heartbeat_interval": 0.01,
            "check_sync_interval": 3600,
        }
    )
    agent.register_check_type("tcp", TCPCheck)
    sender = agent.heartbeat_sender
    monkeypatch.setattr(
        sender,
        "process",
        SimpleNamespace(
            cpu_percent=lambda interval=None: 0.0,
            memory_info=lambda: SimpleNamespace(rss=1024 * 1024),
        ),
    )
    await agent.load_checks()

    server.is_busy = True
    server.asked.clear()
    await agent.load_checks()
    sender.start()
    beating = asyncio.create_task(sender.send_heartbeat())
    await _until(server, "/heartbeat", 4)
    sender.stop()
    await asyncio.wait_for(beating, 10)

    assert [check.name for check in agent.checks] == ["db-probe"]
    assert agent.admission.held is False
    assert kept.read_bytes() == before
    # It registers nowhere, recovers no key, and its secret stays with it.
    assert {path for path, _ in server.asked} == {"/checks", "/heartbeat"}
    assert not any("x-agent-recovery-secret" in sent for _, sent in server.asked)


async def _reporter(
    tmp_path: Path, answers: list[httpx.Response]
) -> tuple[Reporter, list[dict[str, Any]]]:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return answers.pop(0) if answers else _busy()

    reporter = Reporter(
        {
            "agent_id": "a1",
            "server_url": SERVER_URL,
            "auth_key": "k1",
            "report_storage_path": str(tmp_path),
            "report_max_retries": 2,
            "report_retry_delay": 0,
            "report_batch_size": 5000,
        }
    )
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reporter.running = True
    await reporter._init_storage()
    return reporter, bodies


def _stored(tmp_path: Path, table: str) -> int:
    with closing(sqlite3.connect(str(tmp_path / "pending_reports.db"))) as store:
        return int(store.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


@pytest.mark.parametrize("passes_on", ["second", "stored"])
async def test_a_report_is_sent_again_or_kept_on_disk(
    tmp_path: Path, passes_on: str
) -> None:
    taken = httpx.Response(202, json={"data": {}})
    reporter, bodies = await _reporter(
        tmp_path, [_busy(), taken] if passes_on == "second" else []
    )
    result = {
        "check_id": "c1",
        "result_id": str(UUID(int=7)),
        "timestamp": 1_760_000_000.0,
        "success": True,
    }

    await reporter.add_result(result)
    await reporter.flush()

    kept = 0 if passes_on == "second" else 1
    assert _stored(tmp_path, "pending_batches") == kept
    assert _stored(tmp_path, "dead_letters") == 0
    # The same result each time, which the server stores once.
    sent = [check["result_id"] for body in bodies for check in body["checks"]]
    assert sent == [result["result_id"]] * 2


@pytest.mark.parametrize("busy_at", ["start", "results"])
async def test_a_job_is_told_of_again(
    monkeypatch: pytest.MonkeyPatch, busy_at: str
) -> None:
    ran: list[str] = []

    class Recorded(BaseJob):
        job_type = "recorded"

        async def execute(self) -> dict[str, Any]:
            ran.append(self.job_type)
            return {"hosts": 1}

    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        step = request.url.path.rsplit("/", 1)[-1]
        asked.append(step)
        if step == busy_at and asked.count(step) == 1:
            return _busy()
        return httpx.Response(200, json={"data": {"status": "running"}})

    processor = JobProcessor({"server_url": SERVER_URL})
    monkeypatch.setattr(processor, "RETRY_DELAYS", (0.01, 0.01))
    processor.register_job_type(Recorded)
    processor.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    await processor._execute_job({"job_id": str(uuid4()), "job_type": "recorded"})

    assert sorted(asked) == sorted(["start", "results", busy_at])
    assert ran == ["recorded"]
