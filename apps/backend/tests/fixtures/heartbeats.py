"""Heartbeats for tests: made, called, missed and watched by an alert."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.heartbeat_call import HeartbeatCall
from app.core.rate_limit import limiter
from app.crud.agent_crud import AgentCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import HeartbeatCallKind
from app.models.heartbeat_model import Heartbeat
from app.models.notification_log_model import NotificationLog
from app.models.status_page_model import StatusPage
from app.schemas.check_schema import CheckUpdate
from app.schemas.heartbeat_schema import HeartbeatCreate, HeartbeatUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.heartbeat_core_service import (
    HeartbeatCoreService,
    check_heartbeats,
)
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.mcp_wire import user_with_token
from fixtures.outbox import decide_in, deliver_in
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession


DAY = 86_400
HOUR = 3_600
ADMIN = "/api/v1/admin"


async def bearer(db: AsyncSession, role: str, *scopes: str) -> dict[str, str]:
    _, token = await user_with_token(db, role, list(scopes) or ["*"])
    return {"Authorization": f"Bearer {token}"}


def job_call(*, failed: bool, output: str | None = None) -> HeartbeatCall:
    """The call of a job that ended well, or that failed."""
    kind = HeartbeatCallKind.FAIL if failed else HeartbeatCallKind.SUCCESS
    return HeartbeatCall(kind=kind, text=output)


async def make_heartbeat(db: AsyncSession, **over: Any) -> tuple[UUID, str]:
    check, token = await HeartbeatCoreService.create(
        db,
        HeartbeatCreate(**{"display_name": "nightly", "period_seconds": DAY, **over}),
    )
    return check.id, token


async def set_calls(
    db: AsyncSession, check_id: UUID, *, due: timedelta, called: timedelta | None
) -> None:
    now = utc_now()
    await HeartbeatCRUD.move_deadline(
        db, check_id, now + due, now + called if called is not None else None
    )


async def minute_pass(db: AsyncSession, now: datetime | None = None) -> list[UUID]:
    """The minute job's pass at `now`, on this session."""
    now = now or utc_now()
    started = now - timedelta(days=60)
    missed = [
        check_id
        for check_id in await HeartbeatCoreService.overdue(db, now, started_at=started)
        if await HeartbeatCoreService.record_missed(db, check_id, now)
    ]
    for check_id in await HeartbeatCRUD.down(db):
        await AlertDecisionCoreService.judge_again(db, check_id)
    return missed


async def count_results(db: AsyncSession, check_id: UUID) -> int:
    return (
        await db.scalar(
            select(func.count())
            .select_from(CheckResult)
            .where(CheckResult.check_id == check_id)
        )
        or 0
    )


async def stored_result(
    db: AsyncSession, check_id: UUID, ago: timedelta, *, error: str | None = None
) -> None:
    """A result the heartbeat stored `ago`."""
    check = await db.get(Check, check_id)
    assert check is not None
    await HeartbeatCoreService._store(db, check, utc_now() - ago, error=error)


async def watch_all(db: AsyncSession, **over: Any) -> None:
    alert = make_alert(**{"is_global": True, "resend_interval_minutes": None, **over})
    provider = make_notification_provider(
        config={"post_url": "https://example.test/hook"}
    )
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()
