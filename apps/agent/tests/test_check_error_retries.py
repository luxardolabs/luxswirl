"""A check that succeeds on a retry reports no error, and a misconfigured
comparison is a configuration failure.

A failed attempt's error is the target's text; left on a result that succeeded
it would reach the server with no kind, and a viewer would read it masked by
pattern only.
"""

from __future__ import annotations

import socket
from uuid import uuid4

import asyncpg
import httpx
import pytest
from app.checks import json as json_mod
from app.checks import postgres as pg_mod
from app.checks import tcp as tcp_mod
from app.checks.json import JSONCheck
from app.checks.postgres import PostgreSQLCheck
from app.checks.tcp import TCPCheck
from test_check_error_db_metrics import Connection

pytestmark = pytest.mark.unit

TARGET_TEXT = "tenant-7f3a-private-path"


def _cfg(check_type: str, target: str, **overrides) -> dict:
    return {
        "check_id": str(uuid4()),
        "name": f"{check_type}-adv",
        "check_type": check_type,
        "target": target,
        **overrides,
    }


async def _allowed(*args, **kwargs) -> None:
    return None


def _flaky_connect(first: BaseException):
    calls = {"n": 0}

    async def connect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise first
        return Connection()

    return connect


async def test_postgres_retry_success_carries_no_target_text(monkeypatch) -> None:
    """the database's first refusal (its own text) rides the success."""
    monkeypatch.setattr(pg_mod, "target_allowed", _allowed)
    monkeypatch.setattr(
        pg_mod.asyncpg,
        "connect",
        _flaky_connect(asyncpg.PostgresError(f"server says {TARGET_TEXT}")),
    )

    result = await PostgreSQLCheck(
        _cfg("postgres", "postgresql://u:p@db.example.net:5432/app", retries=2)
    ).run()

    assert result["success"] is True
    # A result carrying target text must carry a kind, or carry no text.
    assert "error_kind" in result or TARGET_TEXT not in (result.get("error") or "")


async def test_control_postgres_first_try_success_has_no_error(monkeypatch) -> None:
    monkeypatch.setattr(pg_mod, "target_allowed", _allowed)

    async def connect(*args, **kwargs):
        return Connection()

    monkeypatch.setattr(pg_mod.asyncpg, "connect", connect)

    result = await PostgreSQLCheck(
        _cfg("postgres", "postgresql://u:p@db.example.net:5432/app", retries=2)
    ).run()

    assert result["success"] is True
    assert "error" not in result


def _json_answer(body: str):
    async def send(client, method, url, **kwargs):
        return httpx.Response(200, text=body, request=httpx.Request(method, url))

    return send


async def test_json_unknown_comparison_is_a_config_failure(monkeypatch) -> None:
    """a comparison the check cannot make is the check's configuration,
    not the target's content."""
    monkeypatch.setattr(json_mod, "ssrf_guarded_send", _json_answer('{"a": 1}'))

    result = await JSONCheck(
        _cfg(
            "json",
            "http://api.example.net/x",
            json_path="a",
            expected_value=1,
            comparison_type="equal",
        )
    ).run()

    assert result["success"] is False
    assert result["error_kind"] == "invalid_config"


async def test_control_json_value_mismatch_is_content(monkeypatch) -> None:
    monkeypatch.setattr(json_mod, "ssrf_guarded_send", _json_answer('{"a": 2}'))

    result = await JSONCheck(
        _cfg("json", "http://api.example.net/x", json_path="a", expected_value=1)
    ).run()

    assert result["error_kind"] == "content_mismatch"


async def test_tcp_retry_success_carries_no_error_without_kind(monkeypatch) -> None:
    """a refused first attempt's error rides the successful second."""
    info = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 443))
    calls = {"n": 0}

    async def address_info(self, host, port):
        return info, None

    class _Transport:
        def abort(self):
            return None

    class _Writer:
        transport = _Transport()

        def get_extra_info(self, name):
            return None

        def close(self):
            return None

        async def wait_closed(self):
            return None

    async def open_connection(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(f"Socket error {TARGET_TEXT}")
        return object(), _Writer()

    monkeypatch.setattr(TCPCheck, "_get_address_info", address_info)
    monkeypatch.setattr(tcp_mod, "assert_ip_allowed", lambda address: None)
    monkeypatch.setattr(tcp_mod.asyncio, "open_connection", open_connection)

    result = await TCPCheck(_cfg("tcp", "db.example.net", port=443, retries=2)).run()

    assert result["success"] is True
    assert "error_kind" in result or "error" not in result
