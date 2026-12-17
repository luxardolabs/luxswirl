"""A database check that succeeds on a retry names no failure in its metrics."""

from __future__ import annotations

from uuid import uuid4

import asyncpg
import pytest
from app.checks import postgres as pg_mod
from app.checks.postgres import PostgreSQLCheck

pytestmark = pytest.mark.unit


def _cfg(**overrides) -> dict:
    return {
        "check_id": str(uuid4()),
        "name": "pg-adv",
        "check_type": "postgres",
        "target": "postgresql://u:p@db.example.net:5432/app",
        **overrides,
    }


async def _allowed(*args, **kwargs) -> None:
    return None


class _Conn:
    async def fetch(self, query):
        return []

    async def close(self):
        return None


async def test_postgres_retry_success_metrics_name_no_failure(monkeypatch) -> None:
    """The success drops the failed attempt's error and kind, but its
    metrics section still names the failed attempt's kind: the panel's DB card
    draws a red DATABASE ERROR badge on a successful result."""
    calls = {"n": 0}

    async def connect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncpg.PostgresError("first attempt refused")
        return _Conn()

    monkeypatch.setattr(pg_mod, "target_allowed", _allowed)
    monkeypatch.setattr(pg_mod.asyncpg, "connect", connect)

    result = await PostgreSQLCheck(_cfg(retries=2)).run()

    assert result["success"] is True
    assert "error_type" not in result
    assert result["metrics"]["postgres"]["error_type"] is None


async def test_control_postgres_first_try_success_metrics_clean(monkeypatch) -> None:
    async def connect(*args, **kwargs):
        return _Conn()

    monkeypatch.setattr(pg_mod, "target_allowed", _allowed)
    monkeypatch.setattr(pg_mod.asyncpg, "connect", connect)

    result = await PostgreSQLCheck(_cfg(retries=2)).run()

    assert result["success"] is True
    assert result["metrics"]["postgres"]["error_type"] is None
