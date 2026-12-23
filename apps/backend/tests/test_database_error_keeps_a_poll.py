"""A database error answered to an HTMX poll leaves the polling element in the page.

A maintenance job's status polls itself every second with hx-swap="outerHTML":
an answer that is swapped in without the hx-trigger removes the element that
polls, so one statement timeout ends the job's progress, its outcome and its
Cancel button until the page is reloaded.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.auth_core_service import AuthCoreService
from app.services.views.maintenance_job_view_service import MaintenanceJobViewService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HX = {"HX-Request": "true", "Accept": "*/*"}
BUILD = "build_status_partial_context"


@pytest_asyncio.fixture
async def poll(db: AsyncSession) -> AsyncIterator[tuple[AsyncClient, str]]:
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    job = MaintenanceJob(
        kind="bulk_check_delete", owner_id=user.id, params={"check_ids": []}
    )
    db.add(job)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c, app.url_path_for("maintenance_jobs.status", job_id=str(job.id))


def _keeps_polling(resp: Response) -> bool:
    """The answer swaps nothing, or draws the polling element again."""
    return resp.headers.get("HX-Reswap") == "none" or "hx-trigger" in resp.text


async def _timed_out(db: AsyncSession, *_: Any, **__: Any) -> dict[str, Any]:
    async with db.begin_nested():
        await db.execute(text("SET LOCAL statement_timeout = 50"))
        await db.execute(text("SELECT pg_sleep(5)"))
    raise AssertionError("the statement was not cancelled")


async def _database_away(*_: Any, **__: Any) -> dict[str, Any]:
    """What a restarting database gives: asyncpg's refused connection, an OSError that
    SQLAlchemy does not wrap."""
    await asyncio.open_connection("127.0.0.1", 1)
    raise AssertionError("something listens on port 1")


async def _refused(*_: Any, **__: Any) -> dict[str, Any]:
    raise ValueError("refused")


async def test_control_a_poll_draws_the_polling_element_again(
    poll: tuple[AsyncClient, str],
) -> None:
    client, url = poll
    resp = await client.get(url, headers=HX)
    assert resp.status_code == 200
    assert 'hx-trigger="every 1s"' in resp.text
    assert 'hx-swap="outerHTML"' in resp.text


async def test_control_a_value_error_leaves_the_polling_element(
    poll: tuple[AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, url = poll
    monkeypatch.setattr(MaintenanceJobViewService, BUILD, _refused)
    resp = await client.get(url, headers=HX)
    assert resp.status_code == 400
    assert _keeps_polling(resp), dict(resp.headers)


async def test_a_statement_timeout_leaves_the_polling_element(
    poll: tuple[AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, url = poll
    monkeypatch.setattr(MaintenanceJobViewService, BUILD, _timed_out)
    resp = await client.get(url, headers=HX)
    assert resp.status_code == 500
    assert _keeps_polling(resp), dict(resp.headers)


async def test_a_refused_connection_leaves_the_polling_element(
    poll: tuple[AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, url = poll
    monkeypatch.setattr(MaintenanceJobViewService, BUILD, _database_away)
    resp = await client.get(url, headers=HX)
    assert resp.status_code == 500
    assert _keeps_polling(resp), dict(resp.headers)
    assert "127.0.0.1" not in resp.text + str(resp.headers)
