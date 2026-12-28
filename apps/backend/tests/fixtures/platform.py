"""LuxSwirl's own watch, run a minute at a time on the test's own session."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.models.platform_problem_model import PlatformProblem
from app.schemas.platform_health_schema import PlatformWatchCounts
from app.services.core.alerting_choice_core_service import AlertingChoiceCoreService
from app.services.core.platform_watch_core_service import PlatformWatchCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.outbox import deliver_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class Platform:
    """An install with one agent, and a clock the test moves."""

    def __init__(self, db: AsyncSession, agent: Agent) -> None:
        self.db = db
        self.agent = agent
        self.now = utc_now()

    async def watch(
        self, minutes: float = 0, *, heard: bool = True, **figures: Any
    ) -> PlatformWatchCounts:
        """The pass `minutes` later, the agent's heartbeat before it saying `figures`,
        and what it decided delivered."""
        self.now += timedelta(minutes=minutes)
        for name, value in figures.items():
            setattr(self.agent, name, value)
        if heard:
            self.agent.last_seen = self.now
        await self.db.flush()
        counts = await PlatformWatchCoreService.observe(self.db, self.now)
        notices = await PlatformWatchCoreService.decide(self.db, self.now, counts)
        for notice in notices:
            await PlatformWatchCoreService.record(self.db, notice, counts)
        await deliver_in(self.db)
        await AlertingChoiceCoreService.settle(self.db)
        return counts

    async def problems(self) -> list[PlatformProblem]:
        rows = await self.db.scalars(
            select(PlatformProblem).order_by(PlatformProblem.began_at)
        )
        return list(rows)

    async def problem(self) -> PlatformProblem:
        (only,) = await self.problems()
        return only


async def make_platform(db: AsyncSession, **agent: Any) -> Platform:
    row = make_agent(**{"agent_name": "nas", "last_seen": utc_now(), **agent})
    db.add(row)
    await db.flush()
    return Platform(db, row)


async def platform_alert(
    db: AsyncSession, *hosts: str, **over: Any
) -> tuple[Alert, list[NotificationProvider]]:
    """A platform alert sent through a webhook at each of `hosts`."""
    alert = make_alert(
        **{"trigger_type": "platform_health", "trigger_config": {}, **over}
    )
    providers = [
        make_notification_provider(
            friendly_name=host, config={"post_url": f"https://{host}/hook"}
        )
        for host in hosts
    ]
    db.add_all([alert, *providers])
    await db.flush()
    db.add_all(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
        for provider in providers
    )
    await db.flush()
    return alert, providers


def minutes_ago(minutes: float) -> datetime:
    return utc_now() - timedelta(minutes=minutes)


async def age_words(db: AsyncSession, problem_id: UUID, *, minutes: float) -> None:
    """As if every notification about the problem had been written that much earlier."""
    by = timedelta(minutes=minutes)
    for row in await db.scalars(
        select(NotificationLog).where(NotificationLog.platform_problem_id == problem_id)
    ):
        row.sent_at -= by
        if row.delivered_at is not None:
            row.delivered_at -= by
    await db.flush()
