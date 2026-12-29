"""The agent uploads artifacts as itself: its own key and its own id.

The server authenticates POST /api/v1/agent/artifacts like a report, by the agent
named in the body proving its own key, so the upload must carry both.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.agent import http_client, result_processor
from app.agent.reporter import Reporter
from app.agent.result_processor import ARTIFACT_MAX_BYTES, ResultProcessor

pytestmark = pytest.mark.unit


@pytest_asyncio.fixture
async def seen() -> AsyncIterator[list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json={"data": {}})

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    try:
        yield requests
    finally:
        await http_client.aclose_all()


def _result() -> dict[str, Any]:
    return {
        "check_id": "c1",
        "result_id": "r1",
        "timestamp": 1_760_000_000.0,
        "artifacts": [
            {
                "type": "screenshot",
                "content_type": "image/png",
                "filename": "shot.png",
                "data": b"png",
                "size_bytes": 3,
            }
        ],
    }


async def test_the_upload_carries_the_agent_id_and_its_own_key(
    seen: list[httpx.Request], tmp_path: Path
) -> None:
    config: dict[str, Any] = {
        "agent_id": "agent-1",
        "server_url": "https://server.example",
        "auth_key": "luxswirl_ak_own",
        "report_storage_path": str(tmp_path),
    }
    processor = ResultProcessor(
        config=config, reporter=Reporter(config), result_queue=asyncio.Queue()
    )
    result = _result()

    await processor.upload_artifacts(result)

    assert len(seen) == 1
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == "https://server.example/api/v1/agent/artifacts"
    assert seen[0].headers["Authorization"] == "Bearer luxswirl_ak_own"
    assert body["agent_id"] == "agent-1"
    assert body["check_id"] == "c1"
    assert "artifacts" not in result


async def test_an_artifact_past_the_proxy_limit_is_not_sent(
    seen: list[httpx.Request], tmp_path: Path
) -> None:
    config: dict[str, Any] = {
        "agent_id": "agent-1",
        "server_url": "https://server.example",
        "auth_key": "luxswirl_ak_own",
        "report_storage_path": str(tmp_path),
    }
    processor = ResultProcessor(
        config=config, reporter=Reporter(config), result_queue=asyncio.Queue()
    )
    result = _result()
    result["artifacts"].append(
        {
            "type": "trace",
            "content_type": "application/zip",
            "filename": "trace.zip",
            "data": b"z" * (ARTIFACT_MAX_BYTES + 1),
            "size_bytes": ARTIFACT_MAX_BYTES + 1,
        }
    )

    await processor.upload_artifacts(result)

    assert [json.loads(r.content)["filename"] for r in seen] == ["shot.png"]


def _busy(status: int, *, ours: bool = True) -> httpx.Response:
    body = {"error": "AGENT_BUSY", "message": "busy", "errors": [], "request_id": None}
    return httpx.Response(status, json=body if ours else {"detail": "a proxy"})


@pytest.mark.parametrize(
    ("answers", "stopping", "sent"),
    [
        ([_busy(503), httpx.Response(201, json={"data": {}})], False, 2),
        ([_busy(409), httpx.Response(201, json={"data": {}})], False, 2),
        ([_busy(503)] * 9, False, 3),
        ([_busy(503)] * 9, True, 1),
        ([_busy(503, ours=False)] * 9, False, 1),
        ([_busy(403)] * 9, False, 1),
    ],
    ids=["held-agent", "held-check", "bounded", "stopping", "a-proxys", "refused"],
)
async def test_an_artifact_answered_busy_is_sent_again_a_few_times(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answers: list[httpx.Response],
    stopping: bool,
    sent: int,
) -> None:
    monkeypatch.setattr(result_processor, "BUSY_RETRY_DELAYS", (0.0, 0.0))
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        told = answers[len(bodies) - 1]
        return httpx.Response(told.status_code, content=told.content)

    http_client._server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    config: dict[str, Any] = {
        "agent_id": "agent-1",
        "server_url": "https://server.example",
        "auth_key": "luxswirl_ak_own",
        "report_storage_path": str(tmp_path),
    }
    processor = ResultProcessor(
        config=config, reporter=Reporter(config), result_queue=asyncio.Queue()
    )
    if not stopping:
        processor.start()
    result = _result()
    try:
        await processor.upload_artifacts(result)
    finally:
        await http_client.aclose_all()

    assert len(bodies) == sent
    assert len(set(bodies)) == 1
    assert "artifacts" not in result


@pytest.mark.parametrize(
    ("busy", "sent"),
    [
        # Held throughout: the tries of the first, and none of the rest.
        (range(1, 99), ["0", "0", "0"]),
        # Held twice, for a moment: all are sent.
        ((1, 3), ["0", "0", "1", "1", "2", "3"]),
    ],
    ids=["held-throughout", "held-for-a-moment"],
)
async def test_the_artifacts_of_one_result_share_the_tries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, busy: Any, sent: list[str]
) -> None:
    monkeypatch.setattr(result_processor, "BUSY_RETRY_DELAYS", (0.0, 0.0))
    names: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        names.append(json.loads(request.content)["filename"])
        if len(names) in busy:
            return _busy(503)
        return httpx.Response(201, json={"data": {}})

    monkeypatch.setattr(
        http_client,
        "_server_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    config: dict[str, Any] = {
        "agent_id": "agent-1",
        "server_url": "https://server.example",
        "report_storage_path": str(tmp_path),
    }
    processor = ResultProcessor(
        config=config, reporter=Reporter(config), result_queue=asyncio.Queue()
    )
    processor.start()
    result = _result()
    result["artifacts"] = [
        {**result["artifacts"][0], "filename": str(n)} for n in range(4)
    ]

    await processor.upload_artifacts(result)

    assert names == sent
