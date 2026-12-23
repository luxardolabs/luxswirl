"""A metric that could not be read is logged with what went wrong.

The line is the only statement of it: the metric is then written as 0 or {} and
no exception leaves the collector.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from app.core.logging_config import JsonFormatter
from app.crud.job_crud import JobCRUD
from app.crud.monitoring_crud import MonitoringCRUD
from app.services.core import monitoring_core_service as monitoring
from app.shared.log_redaction import scrub
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _no_relation(db: AsyncSession, *_: Any) -> Any:
    async with db.begin_nested():
        await db.execute(text("SELECT count(*) FROM no_such_view"))


def _written(app_logs: list[logging.LogRecord], message: str) -> str:
    [record] = [r for r in app_logs if r.getMessage() == message]
    return JsonFormatter("luxswirl", "1", redact=scrub).format(record)


@pytest.mark.parametrize(
    ("owner", "read", "collect", "message"),
    [
        (
            MonitoringCRUD,
            "get_check_results_approx_count",
            "collect_database_metrics",
            "Failed to get check_results approximate count",
        ),
        (
            JobCRUD,
            "get_job_status_summary",
            "collect_operational_metrics",
            "Failed to collect job status counts",
        ),
    ],
    ids=["row-count", "job-counts"],
)
async def test_a_metric_that_cannot_be_read_says_why(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    app_logs: list[logging.LogRecord],
    owner: type,
    read: str,
    collect: str,
    message: str,
) -> None:
    monkeypatch.setattr(owner, read, _no_relation)
    await getattr(monitoring, collect)()
    line = _written(app_logs, message)
    assert "no_such_view" in line or "42P01" in line, line
