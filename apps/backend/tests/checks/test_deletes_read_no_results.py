"""A delete of a check or an agent leaves its results to the database: read into the
server first, a check of a minute has 130,000 of them in 90 days, and an agent has those
of each of its checks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
    make_check_result,
)
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HISTORY = ("check_results", "agent_metrics", "check_artifacts", "alert_check_mappings")


async def _check(db: AsyncSession, check: Check) -> None:
    await CheckCoreService.delete_check(db, check.id)


async def _agent(db: AsyncSession, check: Check) -> None:
    await AgentCoreService.delete_agent(db, check.agent_id, actor_is_admin=True)


@contextmanager
def _statements(db: AsyncSession) -> Iterator[list[str]]:
    """The statements sent that name a table of history, as they are sent."""
    sent: list[str] = []

    def heard(_c: Any, _u: Any, statement: str, *_: Any) -> None:
        sent.extend(
            statement
            for table in HISTORY
            if f"FROM {table}" in statement or f"UPDATE {table}" in statement
        )

    connection = db.sync_session.connection()
    event.listen(connection, "before_cursor_execute", heard)
    try:
        yield sent
    finally:
        event.remove(connection, "before_cursor_execute", heard)


@pytest.mark.parametrize("delete", [_check, _agent], ids=["check", "agent"])
async def test_a_delete_reads_none_of_the_history_it_removes(
    db: AsyncSession, delete: Callable[[AsyncSession, Check], Awaitable[None]]
) -> None:
    agent, alert = make_agent(), make_alert()
    db.add_all([agent, alert])
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=utc_now() - timedelta(minutes=n),
        )
        for n in range(5)
    )
    db.add(AgentMetric(agent_id=agent.id, timestamp=utc_now()))
    db.add(make_alert_check_mapping(alert_id=alert.id, check_id=check.id))
    await db.flush()
    db.expunge_all()

    connection = await db.connection()
    assert connection is not None
    with await db.run_sync(lambda _: _statements(db)) as sent:
        await delete(db, check)

    assert sent == []
    of_check = [
        CheckResult.check_id == check.id,
        AlertCheckMapping.check_id == check.id,
    ]
    for left in of_check:
        assert await db.scalar(select(func.count()).where(left)) == 0
    assert (await db.get(Agent, agent.id) is None) is (delete is _agent)
