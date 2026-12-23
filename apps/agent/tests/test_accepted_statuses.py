"""An HTTP or JSON check passes on any status its `accepted_statuses` names, by
code or by class. Without the field it is judged by `expected_status`, and 200
when it has neither."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent import http_client
from app.agent.check_manager import CheckManager
from app.checks import http as http_check
from app.checks import json as json_check
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.accepted_status import AcceptedStatuses
from app.shared.agent_protocol import FEATURE_ACCEPTED_STATUSES

pytestmark = pytest.mark.unit

CASES = [
    ({"accepted_statuses": ["200", "401"]}, 401, True),
    ({"accepted_statuses": ["200", "401"]}, 403, False),
    ({"accepted_statuses": ["2xx"]}, 204, True),
    ({"accepted_statuses": ["2xx"]}, 301, False),
    ({"accepted_statuses": ["2xx", "401"]}, 401, True),
    ({"accepted_statuses": [200, 401]}, 401, True),
    # the server sends both: the list decides, whatever the single code says
    ({"accepted_statuses": ["401"], "expected_status": 200}, 200, False),
    ({"accepted_statuses": ["401"], "expected_status": 200}, 401, True),
    ({"accepted_statuses": None, "expected_status": 204}, 204, True),
    ({"accepted_statuses": None, "expected_status": 204}, 200, False),
    ({"expected_status": 503}, 503, True),
    ({}, 200, True),
    ({}, 201, False),
]


async def _run(
    monkeypatch: pytest.MonkeyPatch, check_type: str, status: int, **fields: Any
) -> dict[str, Any]:
    """Load a check as the server serves it, and run it against one answer."""

    async def answer(*_: Any, **__: Any) -> httpx.Response:
        return httpx.Response(status, json={"state": "ok"})

    monkeypatch.setattr(http_check, "ssrf_guarded_send", answer)
    monkeypatch.setattr(json_check, "ssrf_guarded_send", answer)
    manager = CheckManager(
        config={},
        cache_file=Path("/nonexistent"),
        credentials=None,
        on_orphaned_agent=None,
    )
    manager.register_check_type("http", HTTPCheck)
    manager.register_check_type("json", JSONCheck)

    async def fetch() -> list[dict[str, Any]]:
        return [
            {
                "id": str(uuid4()),
                "display_name": "c1",
                "check_type": check_type,
                "target": "http://site.test/health",
                "interval_seconds": 60,
                "timeout_seconds": 5,
                "enabled": True,
                "json_path": "state",
                "expected_value": "ok",
                **fields,
            }
        ]

    monkeypatch.setattr(manager, "fetch_checks_from_server", fetch)
    monkeypatch.setattr(manager, "save_checks_cache", lambda *_: None)
    (check,) = await manager.load_checks()
    return await check.run()


@pytest.mark.parametrize("check_type", ["http", "json"])
@pytest.mark.parametrize(("fields", "status", "passes"), CASES)
async def test_a_check_is_judged_by_the_statuses_it_accepts(
    monkeypatch: pytest.MonkeyPatch,
    check_type: str,
    fields: dict[str, Any],
    status: int,
    passes: bool,
) -> None:
    result = await _run(monkeypatch, check_type, status, **fields)

    assert result["success"] is passes, result
    if not passes:
        assert result["error_kind"] == "http_status"


@pytest.mark.parametrize("check_type", ["http", "json"])
async def test_a_refused_status_says_what_was_accepted(
    monkeypatch: pytest.MonkeyPatch, check_type: str
) -> None:
    several = await _run(
        monkeypatch, check_type, 500, accepted_statuses=["200", "401", "3xx"]
    )
    one = await _run(monkeypatch, check_type, 500, expected_status=200)

    assert several["error"] == "Status code 500 is not one of 200, 401, 3xx"
    assert one["error"] == "Status code 500 != expected 200"


@pytest.mark.parametrize("check_type", ["http", "json"])
@pytest.mark.parametrize("bad", [[], ["6xx"], ["20"], ["2x"], [True], [None], "200"])
async def test_statuses_that_name_nothing_fail_the_check_and_say_so(
    monkeypatch: pytest.MonkeyPatch, check_type: str, bad: object
) -> None:
    result = await _run(monkeypatch, check_type, 200, accepted_statuses=bad)

    assert result["success"] is False
    assert result["error_kind"] == "invalid_config"
    assert "ccepted status" in result["error"]


def test_an_entry_is_kept_once_whatever_its_case() -> None:
    assert AcceptedStatuses.parse([200, "200", " 2XX ", "2xx"]).entries == (
        "200",
        "2xx",
    )


async def test_the_agent_says_it_can_judge_them_when_it_fetches_its_checks() -> None:
    asked: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"data": {"checks": []}})

    http_client._server_client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    try:
        await CheckManager(
            config={"agent_id": str(uuid4()), "server_url": "https://server.example"},
            cache_file=Path("/nonexistent"),
            credentials=None,
            on_orphaned_agent=None,
        ).fetch_checks_from_server()
    finally:
        await http_client.aclose_all()

    (request,) = asked
    assert FEATURE_ACCEPTED_STATUSES in request.url.params.get_list("features")
