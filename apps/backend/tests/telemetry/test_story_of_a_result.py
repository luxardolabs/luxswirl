"""One trace, from the check's run on the agent to the notification it led to.

The report, the decision and the delivery are three tasks, each later than the one before;
what they leave each other is a row. The spans here are read where a collector has them.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.telemetry import create_service_span
from app.models.alert_decision_model import AlertDecisionQueue
from app.models.notification_log_model import NotificationLog
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_inbox import STATUS, Inbox, inbox
from fixtures.collector import Collector
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TRACE, RUN = "a" * 31 + "1", "b" * 15 + "2"
QUEUED = "AlertDecisionCoreService.queue"
DECIDED = "AlertDecisionCoreService.decide"
DELIVERED = "NotificationDeliveryCoreService.deliver"


def _within(collector: Collector, span_id: str) -> set[str]:
    """The spans that the one of `span_id` is a step of, itself included, by name."""
    by_id = {span.span_id: span for span in collector.spans}
    names = set()
    while span_id in by_id:
        names.add(by_id[span_id].name)
        span_id = by_id[span_id].parent_id
    return names


async def _report(box: Inbox, minute: int, ok: bool, **result: Any) -> None:
    """A report as the agent's request brings it, in a span as a request has."""
    check = box.scene.check
    with create_service_span("Request", "report", root=True):
        answer = await CheckResultCoreService.process_agent_submission(
            box.scene.db,
            AgentReportSubmission.model_validate(
                {
                    "agent_id": str(box.scene.agents[0].id),
                    "checks": [
                        {
                            "timestamp": (
                                box.start + timedelta(minutes=minute)
                            ).isoformat(),
                            "success": ok,
                            "check_id": str(check.id),
                            "display_name": check.display_name,
                            "check_type": check.check_type,
                            "target": check.target,
                            **result,
                        }
                    ],
                }
            ),
            verified_key_hash=None,
        )
    assert answer["results_processed"] == 1, answer


async def test_a_run_its_decision_and_its_mail_are_one_trace(
    db: AsyncSession, collector: Collector
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await _report(box, 1, False, traceparent=f"00-{TRACE}-{RUN}-01")
        await deliver_in(db)
        assert len(box.messages) == 1

    request = collector.span("Request.report")
    queued, decided, delivered = map(collector.span, (QUEUED, DECIDED, DELIVERED))
    assert {queued.trace_id, decided.trace_id, delivered.trace_id} == {TRACE}
    assert queued.parent_id == RUN
    assert decided.parent_id == queued.span_id
    assert DECIDED in _within(collector, delivered.parent_id)
    # The report is of many runs, so a trace of its own; the run's says which.
    assert request.trace_id != TRACE
    [(linked_trace, linked_span)] = queued.links
    assert linked_trace == request.trace_id
    assert request.name in _within(collector, linked_span)
    assert decided.attributes["check.success"] is False
    assert UUID(decided.attributes["agent.id"]) == box.scene.agents[0].id
    assert delivered.attributes["notification.provider_type"] == "email"
    assert delivered.attributes["notification.status"] == "sent"
    assert delivered.attributes["notification.reached"] is True
    assert not delivered.failed


async def test_without_the_agents_trace_the_story_begins_with_the_report(
    db: AsyncSession, collector: Collector
) -> None:
    """An agent with no collector of its own sends none, and needs none."""
    async with inbox(db, "status_change", STATUS) as box:
        await _report(box, 1, False)
        await deliver_in(db)

    request = collector.span("Request.report")
    decided, delivered = map(collector.span, (DECIDED, DELIVERED))
    assert decided.trace_id == delivered.trace_id == request.trace_id
    assert request.name in _within(collector, decided.parent_id)
    assert DECIDED in _within(collector, delivered.parent_id)


@pytest.mark.parametrize(
    "said",
    [
        "00-" + "0" * 32 + f"-{RUN}-01",
        f"00-{TRACE}-{RUN}",
        "00-" + "z" * 32 + f"-{RUN}-01",
        "x" * 100_000,
        "00-aa\x00",
        {"trace": 1},
        7,
        None,
    ],
)
async def test_a_trace_that_is_none_costs_no_result(
    db: AsyncSession, collector: Collector, said: object
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await _report(box, 1, False, traceparent=said)
        [row] = (await db.execute(select(AlertDecisionQueue))).scalars()
        request = collector.span("Request.report")
        _, trace_id, span_id, sampled = str(row.traceparent).split("-")
        assert (trace_id, sampled) == (request.trace_id, "01")
        assert request.name in _within(collector, span_id)


async def test_a_run_the_agent_did_not_sample_is_not_recorded_here_either(
    db: AsyncSession, collector: Collector
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await _report(box, 1, False, traceparent=f"00-{TRACE}-{RUN}-00")
        await deliver_in(db)
        assert len(box.messages) == 1
    assert [s.name for s in collector.spans if s.trace_id == TRACE] == []


async def test_a_failed_delivery_goes_on_in_the_trace_and_says_no_more(
    db: AsyncSession, collector: Collector
) -> None:
    """Each attempt is a span of the same trace, however much later it is made."""
    async with inbox(db, "status_change", STATUS) as box:
        box.scene.provider.config = {
            **box.scene.provider.config,
            "hostname": "localhost",
            "port": 1,
        }
        await db.flush()
        await _report(box, 1, False, traceparent=f"00-{TRACE}-{RUN}-01")
        await deliver_in(db)
        await deliver_in(db, now=utc_now() + timedelta(minutes=5))

    attempts = [span for span in collector.spans if span.name == DELIVERED]
    assert [a.attributes["notification.attempt"] for a in attempts] == [1, 2]
    assert {a.trace_id for a in attempts} == {TRACE}
    assert all(a.failed for a in attempts)


async def test_a_backlog_marks_at_most_a_hundred_runs(
    db: AsyncSession, collector: Collector
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        check = box.scene.check
        sent = [
            {
                "timestamp": (box.start + timedelta(seconds=i)).isoformat(),
                "success": True,
                "check_id": str(check.id),
                "display_name": check.display_name,
                "check_type": check.check_type,
                "target": check.target,
                "traceparent": f"00-{i + 1:032x}-{RUN}-01",
            }
            for i in range(150)
        ]
        await CheckResultCoreService.process_agent_submission(
            db,
            AgentReportSubmission.model_validate(
                {"agent_id": str(box.scene.agents[0].id), "checks": sent}
            ),
            verified_key_hash=None,
        )
        assert len([s for s in collector.spans if s.name == QUEUED]) == 100
        rows = (await db.execute(select(AlertDecisionQueue))).scalars().all()
        assert len({row.traceparent for row in rows}) == 150
        await decide_in(db)


async def test_a_notification_row_keeps_its_decisions_trace(
    db: AsyncSession, collector: Collector
) -> None:
    async with inbox(db, "status_change", STATUS) as box:
        await _report(box, 1, False, traceparent=f"00-{TRACE}-{RUN}-01")
        await decide_in(db)
        [row] = (await db.execute(select(NotificationLog))).scalars()
        _, trace_id, span_id, _ = str(row.traceparent).split("-")
        assert trace_id == TRACE
        assert DECIDED in _within(collector, span_id)
