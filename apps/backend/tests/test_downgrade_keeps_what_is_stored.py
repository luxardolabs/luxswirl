"""A downgrade from the newest migration, and the upgrade back, on a database in use: no
row is lost, and the server reads what it stored."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from app.core.datetime_utils import utc_now
from app.db.database import engine
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.models.status_page_model import StatusPage
from app.services.core.settings_core_service import SettingsCoreService
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    make_user,
)
from sqlalchemy import select, text

pytestmark = pytest.mark.integration

# The newest migration of release 2026.12.7.
BEFORE = "9b27e4d1a6c3"


def _config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", WORKER_DATABASE_URL)
    return config


@pytest_asyncio.fixture
async def head_again(worker_db: Any) -> AsyncIterator[None]:
    yield
    await asyncio.to_thread(command.upgrade, _config(), "head")


async def _rows() -> dict[str, int]:
    """How many each table holds."""
    async with engine.connect() as c:
        names = await c.scalars(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                " AND tablename <> 'alembic_version'"
            )
        )
        return {
            name: await c.scalar(text(f'SELECT count(*) FROM "{name}"'))
            for name in sorted(names)
        }


async def test_a_downgrade_from_head_and_back_keeps_every_row(
    worker_db: Any, head_again: None
) -> None:
    now = utc_now()
    async with worker_db() as s:
        agent, provider, alert = (
            make_agent(),
            make_notification_provider(),
            make_alert(),
        )
        s.add_all([agent, provider, alert, make_user()])
        await s.flush()
        parent = make_check(
            agent_id=agent.id,
            check_type="http",
            target="https://example.test",
            check_config={"expected_status": 204},
        )
        s.add(parent)
        await s.flush()
        s.add(make_check(agent_id=agent.id, depends_on_check_id=parent.id))
        results = [
            make_check_result(
                check_id=parent.id,
                agent_id=agent.id,
                timestamp=now - timedelta(hours=6 * n),
                success=n % 3 > 0,
            )
            for n in range(40)
        ]
        s.add_all(results)
        await s.flush()
        s.add_all(
            [
                make_alert_check_mapping(alert_id=alert.id, check_id=parent.id),
                make_alert_notification_mapping(
                    alert_id=alert.id, notification_provider_id=provider.id
                ),
                make_notification_log(
                    alert_id=alert.id,
                    notification_provider_id=provider.id,
                    check_result_id=results[0].id,
                    check_result_timestamp=results[0].timestamp,
                ),
                StatusPage(slug="kept", name="Kept"),
                MaintenanceJob(kind="bulk_check_delete", params={"check_ids": []}),
            ]
        )
        await SettingsCoreService.ensure_default_settings(s)
        await s.commit()
        parent_id = parent.id
    before = await _rows()

    await asyncio.to_thread(command.downgrade, _config(), BEFORE)
    older = await _rows()
    await asyncio.to_thread(command.upgrade, _config(), "head")

    assert sum(1 for count in before.values() if count) >= 11
    assert older == {name: before.get(name, 0) for name in older}
    assert await _rows() == before
    async with worker_db() as s:
        stored = await s.scalar(select(Check).where(Check.id == parent_id))
        assert stored.check_config == {"expected_status": 204}
