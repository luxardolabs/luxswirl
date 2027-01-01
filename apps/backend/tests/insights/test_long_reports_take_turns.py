"""A few of the reports that read days of results are read at once, so that whoever asks
for them again and again leaves the server its connections to the database."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from app.core import long_reading
from app.core.exceptions import ReportsBusyException
from app.core.long_reading import Turns
from app.schemas.uptime_report_schema import UptimeReportQuery
from app.services.core.failed_result_core_service import FailedResultCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.recurring_outage_core_service import RecurringOutageCoreService
from app.services.core.summary_report_send_core_service import (
    SummaryReportSendCoreService,
)
from app.services.core.uptime_report_core_service import UptimeReportCoreService
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def turns(monkeypatch: pytest.MonkeyPatch) -> Turns:
    """One turn, waited for as long as no test takes."""
    only = Turns(at_once=1, wait=60)
    monkeypatch.setattr(long_reading, "turns", only)
    return only


_REPORTS: list[Callable[..., Awaitable[Any]]] = [
    FailedResultCoreService.search,
    InsightCoreService.fleet_health,
    InsightCoreService.what_happened,
    InsightCoreService.what_happened_unless_cut_off,
    RecurringOutageCoreService.find,
    SummaryReportSendCoreService.preview,
    SummaryReportSendCoreService.send_now,
    UptimeReportCoreService.report,
]


@pytest.mark.parametrize("report", _REPORTS, ids=lambda report: report.__qualname__)
async def test_a_report_with_no_turn_left_is_refused(
    db: AsyncSession, turns: Turns, report: Callable[..., Awaitable[Any]]
) -> None:
    """At once, where its session holds a connection, and before it reads what it is
    asked."""
    await db.connection()
    async with turns.one(may_wait=True):
        with pytest.raises(ReportsBusyException) as refused:
            await report(db)
    assert (refused.value.status_code, refused.value.error_code) == (
        503,
        "REPORTS_BUSY",
    )


async def test_one_that_waits_holds_no_connection(worker_db: Any, turns: Turns) -> None:
    async with worker_db() as db:
        async with turns.one(may_wait=True):
            asked = asyncio.create_task(
                UptimeReportCoreService.report(db, UptimeReportQuery())
            )
            await asyncio.sleep(0.2)
            assert not asked.done()
            assert not db.in_transaction()
        assert (await asked).groups.items == []


async def test_one_that_waited_long_enough_is_refused() -> None:
    turns = Turns(at_once=1, wait=0.01)
    async with turns.one(may_wait=True):
        with pytest.raises(ReportsBusyException):
            async with turns.one(may_wait=True):
                raise AssertionError("a second turn")
    async with turns.one(may_wait=False):
        pass
