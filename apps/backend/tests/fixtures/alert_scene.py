"""A check, the agents that run it, an alert on it and its webhook provider,
driven as in production: a result comes in an agent's report, the decision
worker decides it, the delivery worker sends what was decided."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID

import httpx
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.notifications.providers.base import NotificationContext
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.outbox import deliver_in
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

# Where the scene's own provider, and the one `second_provider` adds, post to.
FIRST = "example.test"
SECOND = "second.example.test"


class Wire:
    """What each provider was sent, by its URL's host. A host in `dead`
    refuses the connection, an attempt that is tried again; one in `late` takes
    the notification and answers after the provider's timeout."""

    def __init__(self) -> None:
        self.dead: set[str] = set()
        self.late: set[str] = set()
        self.tries = 0
        self.got: list[tuple[str, NotificationContext]] = []

    def told(self, host: str | None = None) -> list[str]:
        """`down` for each outage sent and `up` for each recovery."""
        return [
            "up" if context.is_recovery else "down"
            for at, context in self.got
            if host in (None, at)
        ]


def open_wire() -> Iterator[Wire]:
    """The body of a `wire` fixture: every webhook send lands on the `Wire`."""
    wire = Wire()

    async def _send(self: Any, context: NotificationContext) -> bool:
        wire.tries += 1
        host = httpx.URL(self.config["post_url"]).host
        if host in wire.dead:
            raise httpx.ConnectError("refused")
        wire.got.append((host, context))
        if host in wire.late:
            self.handover.given = True
            raise httpx.ReadTimeout("no answer")
        return True

    with patch(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send", _send
    ):
        yield wire


class Scene:
    """See the module."""

    def __init__(
        self,
        db: AsyncSession,
        agents: list[Agent],
        check: Check,
        alert: Alert,
        provider: NotificationProvider,
    ) -> None:
        self.db = db
        self.agents = agents
        self.check = check
        self.alert = alert
        self.provider = provider

    async def store(
        self,
        who: Agent,
        at: datetime,
        ok: bool,
        *,
        check: Check | None = None,
        sent_at: datetime | None = None,
    ) -> None:
        """One report of one result, stored and queued, nothing decided;
        `sent_at` is the agent's clock as it sent it."""
        target = check or self.check
        answer = await CheckResultCoreService.process_agent_report(
            self.db,
            AgentReportRequest(
                agent_id=who.id,
                timestamp=sent_at,
                checks=[
                    CheckResultCreate(
                        timestamp=at,
                        success=ok,
                        latency_ms=5.0 if ok else None,
                        error=None if ok else "timeout",
                        check_id=str(target.id),
                        display_name=target.display_name,
                        check_type="ping",
                        target="192.0.2.10",
                    )
                ],
            ),
            verified_key_hash=None,
        )
        assert answer["results_processed"] == 1, answer

    async def report(
        self,
        who: Agent,
        at: datetime,
        ok: bool,
        *,
        check: Check | None = None,
        sent_at: datetime | None = None,
    ) -> None:
        """`store`, then decided and delivered."""
        await self.store(who, at, ok, check=check, sent_at=sent_at)
        await deliver_in(self.db)

    async def fail(self, start: datetime, first: int, last: int) -> None:
        """A failing result of the first agent each minute, `first` to `last`."""
        for n in range(first, last + 1):
            await self.report(self.agents[0], start + timedelta(minutes=n), False)

    def owner_and_other(self) -> tuple[Agent, Agent]:
        """Of a distribute check's two agents: the one that runs it, and the
        other of its pool."""
        owner, other = sorted(
            self.agents,
            key=lambda agent: AgentAssignmentCoreService._hrw_score(self.check, agent),
            reverse=True,
        )
        return owner, other

    async def age_log(self, minutes: int) -> None:
        """As if every notification row had been written `minutes` earlier."""
        by = timedelta(minutes=minutes)
        await self.db.flush()
        await self.db.execute(
            update(NotificationLog)
            .values(
                sent_at=NotificationLog.sent_at - by,
                delivered_at=NotificationLog.delivered_at - by,
            )
            .execution_options(synchronize_session=False)
        )
        for row in list(self.db.identity_map.values()):
            if isinstance(row, NotificationLog):
                self.db.expire(row)

    async def age_results(self, minutes: int) -> None:
        """As if every result had been measured `minutes` earlier. Each is written
        again: an update cannot take a row to the chunk of another day."""
        table = CheckResult.__table__
        await self.db.flush()
        rows = [dict(row) for row in (await self.db.execute(select(table))).mappings()]
        await self.db.execute(delete(table))
        for row in list(self.db.identity_map.values()):
            if isinstance(row, CheckResult):
                self.db.expunge(row)
        if rows:
            by = timedelta(minutes=minutes)
            await self.db.execute(
                insert(table), [row | {"timestamp": row["timestamp"] - by} for row in rows]
            )


async def make_scene(
    db: AsyncSession,
    *,
    agents: int = 1,
    mode: str = "manual",
    alert: dict[str, Any] | None = None,
    **check: Any,
) -> Scene:
    made = [make_agent() for _ in range(agents)]
    db.add_all(made)
    await db.flush()
    row = make_check(
        agent_id=made[0].id,
        assignment_mode=mode,
        agent_selector=(
            {"agent_ids": [a.agent_name for a in made]} if mode != "manual" else None
        ),
        **check,
    )
    alert_row = make_alert(**{"resend_interval_minutes": None, **(alert or {})})
    provider = make_notification_provider()
    db.add_all([row, alert_row, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_notification_mapping(
                alert_id=alert_row.id, notification_provider_id=provider.id
            ),
            make_alert_check_mapping(alert_id=alert_row.id, check_id=row.id),
        ]
    )
    await db.flush()
    return Scene(db, made, row, alert_row, provider)


async def second_provider(scene: Scene, **over: Any) -> NotificationProvider:
    """Another provider on the scene's alert, at `SECOND`."""
    provider = make_notification_provider(**over)
    provider.config = {**provider.config, "post_url": f"https://{SECOND}/hook"}
    scene.db.add(provider)
    await scene.db.flush()
    scene.db.add(
        make_alert_notification_mapping(
            alert_id=scene.alert.id, notification_provider_id=provider.id
        )
    )
    await scene.db.flush()
    return provider


async def refused(db: AsyncSession, provider_id: UUID | None = None) -> None:
    """The newest notification of the provider (of every one by default) that still
    waits to be tried again, as a 404 or a refused login leaves it: failed at once."""
    newest = (
        select(func.max(NotificationLog.decision_seq))
        .group_by(NotificationLog.notification_provider_id)
        .scalar_subquery()
    )
    theirs = [] if provider_id is None else [provider_id]
    await db.execute(
        update(NotificationLog)
        .where(
            NotificationLog.decision_seq.in_(newest),
            NotificationLog.status == NotificationStatus.RETRYING,
            *(NotificationLog.notification_provider_id == each for each in theirs),
        )
        .values(
            status=NotificationStatus.FAILED,
            delivered_at=utc_now(),
            next_attempt_at=None,
        )
    )
