"""What the alerts read for one result does not grow with the agent's checks, nor with what
an alert ever sent: it is read for every result that arrives."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
from app.background.alert_decision_worker import decide_queued_alerts
from app.core.datetime_utils import utc_now
from app.crud.agent_crud import AgentCRUD
from app.crud.alert_crud import AlertCRUD
from app.models.check_model import Check
from app.services.core.agent_core_service import AgentCoreService
from fixtures.agent_reports import (
    agent_report,
    check_result,
    seed_agent_with_checks,
    send_report,
)
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

CHECKS = 7


@contextmanager
def _checks_built() -> Iterator[list[Check]]:
    """Each check made an object from a row, whoever asked for it."""
    built: list[Check] = []

    def loaded(check: Check, _context: object) -> None:
        built.append(check)

    event.listen(Check, "load", loaded)
    try:
        yield built
    finally:
        event.remove(Check, "load", loaded)


async def _agent_with_checks(db: AsyncSession) -> tuple[UUID, UUID]:
    """An agent of `CHECKS` checks and one of them, by id; the session holds none."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id) for _ in range(CHECKS)]
    db.add_all(checks)
    await db.flush()
    agent_id, check_id = agent.id, checks[0].id
    db.expunge_all()
    return agent_id, check_id


async def test_deciding_a_result_loads_none_of_the_agents_other_checks(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    agent_id, wanted, _ = await seed_agent_with_checks(worker_db)
    async with worker_db() as s:
        alert, provider = make_alert(), make_notification_provider()
        s.add_all([alert, provider])
        await s.flush()
        s.add_all(
            [
                make_alert_check_mapping(alert_id=alert.id, check_id=wanted),
                make_alert_notification_mapping(
                    alert_id=alert.id, notification_provider_id=provider.id
                ),
            ]
        )
        await s.commit()
    async with worker_db() as s:
        await send_report(
            s, agent_report(agent_id, check_result(wanted, utc_now()), ahead=None)
        )
        await s.commit()

    with _checks_built() as built:
        taken = await decide_queued_alerts()

    assert taken == 1
    assert {c.id for c in built} == {wanted}


async def test_an_agent_says_how_many_checks_it_has_and_loads_none(
    db: AsyncSession,
) -> None:
    agent_id, _ = await _agent_with_checks(db)
    empty = make_agent()
    db.add(empty)
    await db.flush()
    empty_id = empty.id
    db.expunge_all()

    with _checks_built() as built:
        one = await AgentCoreService.get_agent(db, agent_id)
        listed, _ = await AgentCoreService.list_agent_responses(db)
        await AgentCRUD.get_by_name(db, one.agent_name)

    assert built == []
    assert one.check_count == CHECKS
    counts = {a.id: a.check_count for a in listed}
    assert counts[agent_id] == CHECKS
    assert counts[empty_id] == 0


async def test_an_alerts_last_word_on_a_check_is_read_from_an_index(
    db: AsyncSession,
) -> None:
    alert = make_alert()
    db.add(alert)
    await db.flush()
    alert_id = alert.id
    _, check_id = await _agent_with_checks(db)
    sent: list[tuple[str, Any]] = []

    def heard(_c: object, _u: object, statement: str, params: Any, *_: object) -> None:
        sent.append((statement, params))

    connection = (await db.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", heard)
    try:
        await AlertCRUD.get_last_notification_for_dedup(db, alert_id, check_id)
    finally:
        event.remove(connection, "before_cursor_execute", heard)
    statement, params = sent[-1]

    await db.execute(text("SET LOCAL enable_seqscan = off"))
    raw = (await (await db.connection()).get_raw_connection()).driver_connection
    assert raw is not None
    plan = "\n".join(r[0] for r in await raw.fetch(f"EXPLAIN {statement}", *params))

    assert "idx_notification_logs_alert_check" in plan
    assert "Sort" not in plan
