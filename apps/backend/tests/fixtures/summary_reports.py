"""Summary reports for tests: a small fleet that did badly, a mail server, and the
scheduler's pass."""

from __future__ import annotations

import email
import email.policy
from datetime import timedelta
from email.message import EmailMessage
from typing import Any
from uuid import uuid4

from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.notification_provider_model import NotificationProvider
from app.models.summary_report_model import SummaryReport, SummaryReportSend
from fixtures.factories import (
    make_agent,
    make_check,
    make_check_result,
    make_notification_provider,
)
from fixtures.outages import MINUTE, outage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


async def make_mail_provider(
    db: AsyncSession, port: int = 25, **over: Any
) -> NotificationProvider:
    provider = make_notification_provider(
        **{
            "provider_type": "email",
            "friendly_name": "Office mail",
            "config": {
                "hostname": "127.0.0.1",
                "port": port,
                "security": "none",
                "from_email": "from@example.test",
                "to_email": "team@example.test",
            },
            **over,
        }
    )
    db.add(provider)
    await db.flush()
    return provider


async def make_report(
    db: AsyncSession, provider: NotificationProvider | None = None, **over: Any
) -> SummaryReport:
    """A weekly report that is on, due an hour ago unless `over` says otherwise."""
    provider = provider or await make_mail_provider(db)
    report = SummaryReport(
        **{
            "id": uuid4(),
            "name": "All of it",
            "is_enabled": True,
            "frequency": "weekly",
            "weekday": "monday",
            "send_time": "08:00",
            "time_zone": "UTC",
            "scope": "all",
            "tags": [],
            "notification_provider_id": provider.id,
            "next_due_at": utc_now() - HOUR,
            **over,
        }
    )
    db.add(report)
    await db.flush()
    return report


async def make_fleet(db: AsyncSession) -> dict[str, Any]:
    """`web`, up now after an outage of three minutes two days ago and one of two
    minutes ten days ago; `db`, down for the last five minutes; `mail`, always up;
    `idle`, which never reported; `gone`, silent for three days; and `off`, switched
    off."""
    now = utc_now()
    agent: Agent = make_agent(agent_name="nas", tags=["rack-1"])
    db.add(agent)
    await db.flush()
    made: dict[str, Check] = {
        name: make_check(agent_id=agent.id, display_name=name, **over)
        for name, over in {
            "web": {"tags": ["customer"]},
            "db": {
                "tags": ["prod"],
                "check_type": "postgres",
                "target": "postgresql://root:hunter2@db.lan/prod",
            },
            "mail": {"tags": ["customer"]},
            "idle": {},
            "gone": {},
            "off": {"enabled": False},
        }.items()
    }
    db.add_all(made.values())
    await db.flush()

    def passed(name: str, *ago: timedelta) -> list[Any]:
        return [
            make_check_result(
                check_id=made[name].id, agent_id=agent.id, timestamp=now - each
            )
            for each in ago
        ]

    db.add_all(
        [
            *outage(made["web"], agent, now - 2 * DAY, minutes=3),
            *outage(made["web"], agent, now - 10 * DAY, minutes=2),
            *passed("web", MINUTE),
            *passed("mail", 10 * DAY, DAY, MINUTE),
            *passed("db", 10 * MINUTE),
            *(
                make_check_result(
                    check_id=made["db"].id,
                    agent_id=agent.id,
                    timestamp=now - minute * MINUTE,
                    success=False,
                    error="refused postgresql://root:hunter2@db.lan/prod",
                )
                for minute in range(1, 6)
            ),
            *passed("gone", 3 * DAY),
        ]
    )
    await db.flush()
    return {**made, "agent": agent}


async def sends_of(db: AsyncSession, report: SummaryReport) -> list[SummaryReportSend]:
    rows = await db.scalars(
        select(SummaryReportSend)
        .where(SummaryReportSend.report_id == report.id)
        .order_by(SummaryReportSend.made_at)
        .execution_options(populate_existing=True)
    )
    return list(rows)


def read_mail(raw: str) -> EmailMessage:
    message = email.message_from_string(raw, policy=email.policy.default)
    assert isinstance(message, EmailMessage)
    return message
