"""Metrics export worker - sends what /metrics shows to an OpenTelemetry collector.

Single asyncio task launched in main.py lifespan, only while a collector is named
(`app/core/otlp_metrics.py`). Each pass brings the figures up to date as a scrape does and
sends them; one that fails is not sent again, since the next holds the figures of then.
While no database connection is to be had, the connection pool's own figures go alone.
"""

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession

from app.background._ending import end_worker
from app.core.config import settings
from app.core.otlp_metrics import MetricsExport, export_interval, off_reason
from app.db import worker_session
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.shared.logger import get_logger
from app.shared.otlp import refused_settings_said

logger = get_logger("luxswirl.background.metrics_export_worker")

# Opens one transaction: committed on a clean exit, rolled back on an error.
SessionOpener = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_worker_task: asyncio.Task[None] | None = None


async def export_metrics(
    export: MetricsExport, open_session: SessionOpener = worker_session
) -> bool:
    """One pass: the figures as a scrape would show them now, sent; whether they were."""
    async with open_session() as db:
        whole = await MetricsCollectorCoreService.can_refresh(db)
        if whole:
            await MetricsCollectorCoreService.refresh_agent_status(db)
    if not whole:
        return await export.send(MetricsCollectorCoreService.pool_families(), part=True)
    return await export.send(MetricsCollectorCoreService.families())


async def _metrics_export_loop(export: MetricsExport, interval: float) -> None:
    """Main worker loop. Runs until cancelled."""
    logger.info("Metrics export started", extra={"interval_seconds": interval})
    while True:
        # swallowed-exceptions: a pass that fails (the database away) is logged, and the
        # next one sends the figures of then.
        try:
            await export_metrics(export)
        except Exception:
            logger.exception("Metrics export pass failed")
        await asyncio.sleep(interval)


def start_metrics_export() -> None:
    """Start the loop (once), if a collector is named."""
    global _worker_task
    if _worker_task is not None:
        return
    reason = off_reason()
    if reason is not None:
        logger.info("Metrics export off", extra={"reason": reason})
        return
    with refused_settings_said("metrics"):
        export = MetricsExport(
            version=settings.app_version, environment=settings.server.environment
        )
        _worker_task = asyncio.create_task(
            _metrics_export_loop(export, export_interval()), name="metrics_export"
        )


async def stop_metrics_export() -> None:
    """Stop the loop."""
    global _worker_task
    if _worker_task is None:
        return
    await end_worker(_worker_task, "metrics_export")
    _worker_task = None
