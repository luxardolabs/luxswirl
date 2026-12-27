"""Maintenance windows for the alert tests: one open around now, closed on demand,
and the pass that judges what it held."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from app.background.alert_decision_worker import judge_released_alerts
from app.core.datetime_utils import utc_now
from app.crud.maintenance_window_crud import MaintenanceWindowCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import MaintenanceWindowKind
from app.models.maintenance_window_model import MaintenanceHold, MaintenanceWindow
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.outbox import deliver_in


async def open_window(
    db: AsyncSession,
    *,
    checks: Collection[UUID] = (),
    agents: Collection[UUID] = (),
    since: float = 60,
    left: float = 60,
    **over: Any,
) -> MaintenanceWindow:
    """A one-off window opened `since` minutes ago, with `left` to go. The checks were
    last changed long before it."""
    now = utc_now()
    for check in await db.scalars(select(Check)):
        check.updated_at = now - timedelta(days=2)
    window = MaintenanceWindow(
        **{
            "id": uuid4(),
            "name": "patch night",
            "kind": MaintenanceWindowKind.ONCE,
            "starts_at": now - timedelta(minutes=since),
            "ends_at": now + timedelta(minutes=left),
            "days": [],
            "tags": [],
            "time_zone": "UTC",
            "include_dependents": False,
            **over,
        }
    )
    await MaintenanceWindowCRUD.save(db, window)
    await MaintenanceWindowCRUD.name_checks(db, window.id, checks)
    await MaintenanceWindowCRUD.name_agents(db, window.id, agents)
    return window


async def close_window(
    db: AsyncSession, window: MaintenanceWindow, *, ago: float = 1
) -> None:
    """As if it had closed `ago` minutes ago."""
    window.ends_at = utc_now() - timedelta(minutes=ago)
    await db.flush()


async def look_in(db: AsyncSession) -> int:
    """One look of the worker at what windows held, then decide and deliver what is due,
    on the test's own session. How many checks were judged again."""

    @asynccontextmanager
    async def same_session() -> AsyncIterator[AsyncSession]:
        yield db

    judged = await judge_released_alerts(same_session)
    # A row that was held is asked for again within the minute.
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    return judged


async def wait_out(db: AsyncSession, *, heard: bool = True, waited: float = 2) -> None:
    """As if `waited` minutes had passed since what a window held was first seen free,
    the agents `heard` since."""
    fresh = {"populate_existing": True}
    for hold in await db.scalars(select(MaintenanceHold).execution_options(**fresh)):
        if hold.uncovered_at is not None:
            hold.uncovered_at -= timedelta(minutes=waited)
    for agent in await db.scalars(select(Agent).execution_options(**fresh)):
        if heard and agent.last_seen is not None:
            agent.last_seen = utc_now()
    await db.flush()


async def release_in(db: AsyncSession, *, heard: bool = True, waited: float = 2) -> int:
    """`look_in`, and again `waited` minutes later (`wait_out`): long enough for the
    results measured in the window to be in. How many checks were judged."""
    judged = await look_in(db)
    await wait_out(db, heard=heard, waited=waited)
    return judged + await look_in(db)


async def holds(db: AsyncSession, *, still: bool | None = None) -> list[str]:
    """The names of the windows that held something, oldest first."""
    query = select(MaintenanceHold.window_name).order_by(MaintenanceHold.created_at)
    if still is not None:
        query = query.where(
            MaintenanceHold.released_at.is_(None)
            if still
            else MaintenanceHold.released_at.is_not(None)
        )
    return list(await db.scalars(query))
