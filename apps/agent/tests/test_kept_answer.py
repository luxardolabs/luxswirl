"""A failed http or json check sends the start of its answer when it is set to, and
never otherwise: an answer can hold personal data or a token."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent.check_manager import CheckManager
from app.agent.result_limits import fit_result
from app.checks import http as http_check
from app.checks import json as json_check
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]

FAILS = [{"on": "body", "op": "contains", "value": "Welcome"}]
FAILS_JSON = [{"query": "state", "op": "eq", "value": "up"}]


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
    *,
    check_type: str = "http",
    status: int = 200,
    content_type: str = "text/html; charset=utf-8",
    **fields: Any,
) -> dict[str, Any]:
    """Load a check as the server serves it, and run it against one answer."""

    async def send(*_: Any, **__: Any) -> httpx.Response:
        return httpx.Response(
            status, content=content, headers={"Content-Type": content_type}
        )

    monkeypatch.setattr(http_check, "ssrf_guarded_send", send)
    monkeypatch.setattr(json_check, "ssrf_guarded_send", send)
    manager = CheckManager(
        config={},
        cache_file=Path("/nonexistent"),
        credentials=None,
        on_orphaned_agent=None,
    )
    manager.register_check_type("http", HTTPCheck)
    manager.register_check_type("json", JSONCheck)
    served = {
        "id": str(uuid4()),
        "display_name": "c",
        "check_type": check_type,
        "target": "http://192.0.2.10/",
        "assertions": FAILS if check_type == "http" else FAILS_JSON,
        "keep_failed_answer": True,
        **fields,
    }

    async def fetch() -> list[dict[str, Any]]:
        return [served]

    monkeypatch.setattr(manager, "fetch_checks_from_server", fetch)
    monkeypatch.setattr(manager, "save_checks_cache", lambda *_: None)
    (check,) = await manager.load_checks()
    return await check.run()


@pytest.mark.parametrize(
    ("check_type", "status", "content"),
    [
        ("http", 200, b"Access denied"),
        ("http", 503, b"Access denied"),
        ("json", 200, b'{"state": "down"}'),
        ("json", 200, b"<html>not json"),
        ("json", 500, b'{"error": "no database"}'),
    ],
)
async def test_a_failed_check_set_to_keeps_the_answer(
    monkeypatch: pytest.MonkeyPatch, check_type: str, status: int, content: bytes
) -> None:
    result = await _run(monkeypatch, content, check_type=check_type, status=status)

    assert result["success"] is False
    assert result["response_data"] == content.decode()


@pytest.mark.parametrize("off", [None, False, "true"])
@pytest.mark.parametrize("check_type", ["http", "json"])
async def test_none_is_sent_unless_the_check_says_so(
    monkeypatch: pytest.MonkeyPatch, check_type: str, off: object
) -> None:
    result = await _run(
        monkeypatch, b"{}", check_type=check_type, keep_failed_answer=off
    )

    assert result["success"] is False
    assert "response_data" not in result


@pytest.mark.parametrize("check_type", ["http", "json"])
async def test_a_check_that_passes_sends_none(
    monkeypatch: pytest.MonkeyPatch, check_type: str
) -> None:
    content = b'{"state": "up", "greeting": "Welcome"}'
    result = await _run(monkeypatch, content, check_type=check_type)

    assert result["success"] is True, result.get("error")
    assert "response_data" not in result


async def test_only_the_start_is_sent_whole_characters_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _run(monkeypatch, b"a" + "\u2603".encode() * 5000)

    # 4,096 bytes: the letter, 1,365 snowmen of three bytes each, and no half of one.
    assert result["response_data"] == "a" + "\u2603" * 1365


async def test_an_answer_of_any_bytes_is_sent_as_text_the_server_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = await _run(monkeypatch, bytes(range(256)) * 40)
    latin = await _run(
        monkeypatch, b"caf\xe9", content_type="text/html; charset=iso-8859-1"
    )
    empty = await _run(monkeypatch, b"")

    kept = fit_result(binary)["response_data"]
    assert len(kept) <= 4096 and "\x00" not in kept
    assert latin["response_data"] == "caf\u00e9"
    assert "response_data" not in empty
