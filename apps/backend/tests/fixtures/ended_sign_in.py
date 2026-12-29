"""Requests whose sign-in ends while they run, and what the database then holds."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from app.core.config import settings
from app.core.display_settings import current_display_settings
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def signed_in_client(token: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
        cookies={settings.security.session_cookie_name: token},
    )


def end_after_sign_in(
    monkeypatch: pytest.MonkeyPatch, end: Callable[[], Awaitable[None]]
) -> None:
    """Have `end` run right after a request's sign-in check, before its work."""
    verify = AuthCoreService.verify_session

    async def then_ended(self: Any, db: Any, token: str) -> Any:
        found = await verify(self, db, token)
        await end()
        return found

    monkeypatch.setattr(AuthCoreService, "verify_session", then_ended)


async def stored_state(db: AsyncSession) -> dict[str, str | None]:
    """A digest of every table but the sessions, of the database's own jobs, and what
    the server holds in memory of its settings."""
    names = await db.scalars(
        text(
            "select tablename from pg_tables where schemaname = 'public'"
            " and tablename <> 'sessions' order by 1"
        )
    )
    found: dict[str, str | None] = {}
    for name in names.all():
        found[name] = await db.scalar(
            text(
                "select md5(coalesce(string_agg(t::text, '|' order by t::text), ''))"
                f' from "{name}" t'
            )
        )
    jobs = text(
        "select proc_name, hypertable_name, config::text"
        " from timescaledb_information.jobs order by 1, 2, 3"
    )
    found["jobs of the database"] = str((await db.execute(jobs)).all())
    found["memory"] = str(current_display_settings())
    return found


async def waits_for_a_lock(worker_db: Any) -> None:
    """Return once a request waits on a row another transaction holds."""
    async with asyncio.timeout(20):
        while True:
            async with worker_db() as s:
                waiting = await s.scalar(
                    text(
                        "select count(*) from pg_stat_activity"
                        " where wait_event_type = 'Lock'"
                        " and datname = current_database()"
                    )
                )
            if waiting:
                return
            await asyncio.sleep(0.05)
