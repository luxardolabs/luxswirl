"""How full the database's connection pool is: on /metrics, to a collector, on the page."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from app.background.metrics_export_worker import export_metrics
from app.core.config import settings
from app.core.otlp_metrics import MetricsExport
from app.core.rate_limit import limiter
from app.db import database
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.views.metrics_view_service import MetricsViewService
from fastapi import HTTPException
from fixtures.collector import Collector
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.integration

_PREFIX = "luxswirl_database_pool_"
MOST = f"{_PREFIX}max_connections"
IN_USE = f"{_PREFIX}connections_in_use"
IDLE = f"{_PREFIX}connections_idle"
ALL = {MOST, IN_USE, IDLE}
# One of the server's own that has a figure whether or not a database was asked.
ANOTHER = "luxswirl_total_checks"


def _figures(exposition: str) -> dict[str, float]:
    return {
        name: float(value)
        for name, value in re.findall(r"^(\w+) (\S+)$", exposition, re.MULTILINE)
    }


def _now() -> dict[str, float]:
    page = _figures(MetricsCollectorCoreService.generate().decode())
    return {name: value for name, value in page.items() if name in ALL}


@asynccontextmanager
async def _pool(
    monkeypatch: pytest.MonkeyPatch, *, size: int, overflow: int = 0, timeout: float
) -> AsyncIterator[AsyncEngine]:
    """The app on a small pool."""
    usual = database.engine
    small = create_async_engine(
        usual.url,
        pool_size=size,
        max_overflow=overflow,
        pool_timeout=timeout,
        pool_pre_ping=True,
    )
    bound = database.AsyncSessionLocal.kw["bind"]
    database.AsyncSessionLocal.configure(bind=small)
    with monkeypatch.context() as patch:
        patch.setattr(database, "engine", small)
        patch.setattr(settings.database, "max_overflow", overflow)
        try:
            yield small
        finally:
            database.AsyncSessionLocal.configure(bind=bound)
            await small.dispose()


async def test_what_the_pool_holds(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _pool(monkeypatch, size=1, overflow=1, timeout=0.5) as small:
        assert _now() == {MOST: 2, IN_USE: 0, IDLE: 0}

        first, second = await small.connect(), await small.connect()
        assert _now() == {MOST: 2, IN_USE: 2, IDLE: 0}

        # One that waits and gives up changes nothing of what is held.
        with pytest.raises(PoolTimeoutError):
            await small.connect()
        assert _now() == {MOST: 2, IN_USE: 2, IDLE: 0}

        # Given back, one stays open and the one past the pool's size is closed.
        await first.close()
        assert _now() == {MOST: 2, IN_USE: 1, IDLE: 1}
        await second.close()
        assert _now() == {MOST: 2, IN_USE: 0, IDLE: 1}


async def _scrape(token: str | None = None) -> tuple[Response, float]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"} if token else {},
    ) as client:
        began = time.monotonic()
        answer = await client.get("/metrics")
        return answer, time.monotonic() - began


async def _set(maker: Any, **values: Any) -> None:
    async with maker() as s:
        await SettingsCoreService.ensure_default_settings(s)
        for name, value in values.items():
            await SettingsCoreService.update_setting(s, f"metrics.{name}", value)
        await s.commit()


async def test_a_scrape_while_the_pool_is_full(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prometheus gives a scrape 10 s, and the pool lets a request wait for 30."""
    await _set(worker_db)
    async with _pool(monkeypatch, size=1, timeout=30) as small:
        whole, _ = await _scrape()
        assert {*ALL, ANOTHER} <= _figures(whole.text).keys()

        async with small.connect():
            full, took = await _scrape()
            assert full.status_code == 200, full.text
            assert took < 8
            said = _figures(full.text)
            # What needs the database to be right is left out, as a failed scrape's is.
            assert said.keys() == ALL
            assert (said[MOST], said[IN_USE], said[IDLE]) == (1, 1, 0)

        again, _ = await _scrape()
        assert {*ALL, ANOTHER} <= _figures(again.text).keys()


async def test_a_full_pool_opens_the_scrape_to_nobody(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _set(worker_db, auth_required=True, bearer_token="scrape-token")
    async with _pool(monkeypatch, size=1, timeout=30) as small:
        assert (await _scrape("scrape-token"))[0].status_code == 200
        async with small.connect():
            for token, status in (("scrape-token", 200), ("wrong", 401), (None, 401)):
                answer, _ = await _scrape(token)
                assert answer.status_code == status
                assert (MOST in answer.text) is (status == 200)

        await _set(worker_db, enabled=False)
        assert (await _scrape("scrape-token"))[0].status_code == 404
        async with small.connect():
            assert (await _scrape("scrape-token"))[0].status_code == 404


async def test_a_full_pool_before_the_first_scrape(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether /metrics is on, and whose it is, was never read: nothing is shown."""
    monkeypatch.setattr("app.services.views.metrics_view_service.last_rules", None)
    async with (
        _pool(monkeypatch, size=1, timeout=30) as small,
        small.connect(),
        worker_db() as session,
    ):
        with pytest.raises(HTTPException) as refused:
            await MetricsViewService.build_exposition(session, None)
    assert refused.value.status_code == 503


def _sent(collector: Collector) -> dict[str, tuple[str, float]]:
    return {
        metric.name: (
            metric.WhichOneof("data"),
            getattr(metric, metric.WhichOneof("data")).data_points[0].as_double,
        )
        for request in collector.metric_requests
        for resource in request.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


@pytest.fixture
def export(collector: Collector, monkeypatch: pytest.MonkeyPatch) -> MetricsExport:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    return MetricsExport(version="test", environment="testing")


async def test_a_collector_is_sent_the_same(
    worker_db: Any,
    collector: Collector,
    export: MetricsExport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        _pool(monkeypatch, size=1, overflow=1, timeout=30) as small,
        small.connect(),
    ):
        assert await export_metrics(export)
        sent = _sent(collector)
        assert sent.keys() >= {*ALL, ANOTHER}
        assert {name: sent[name] for name in ALL} == {
            MOST: ("gauge", 2),
            IN_USE: ("gauge", 1),
            IDLE: ("gauge", 1),
        }

        # Full: the pool's own go alone.
        collector.clear()
        async with small.connect():
            assert await export_metrics(export)
        sent = _sent(collector)
        assert sent.keys() == ALL
        assert sent[IN_USE] == ("gauge", 2)


async def _page(db: AsyncSession, path: str) -> str:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, token)
        answer = await client.get(path)
    assert answer.status_code == 200
    return " ".join(answer.text.split())


@pytest.mark.parametrize("path", ["/database-health", "/database-health/refresh"])
async def test_the_database_health_page_says_it(db: AsyncSession, path: str) -> None:
    most = settings.database.pool_size + settings.database.max_overflow
    assert re.search(rf"Connections in use: \d+ of {most}\b", await _page(db, path))
