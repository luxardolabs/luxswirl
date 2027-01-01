"""A run still going hides no call missed after another run has ended."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.models.heartbeat_run_model import HeartbeatRun
from fixtures.heartbeat_groups import the_jobs_machine
from fixtures.heartbeats import HOUR, make_heartbeat, minute_pass, set_calls
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("first_run_goes_on", [False, True])
async def test_a_host_that_died_after_another_run_ended_is_missed(
    db: AsyncSession, first_run_goes_on: bool
) -> None:
    check_id, token = await make_heartbeat(
        db, period_seconds=HOUR, grace_seconds=600, max_run_seconds=24 * HOUR
    )
    one, two = uuid4(), uuid4()
    async with the_jobs_machine() as http:
        at = f"/api/v1/ping/{token}"
        if first_run_goes_on:
            assert (await http.post(f"{at}/start?rid={one}")).status_code == 200
        assert (await http.post(f"{at}/start?rid={two}")).status_code == 200
        assert (await http.post(f"{at}?rid={two}")).status_code == 200
    now = utc_now()
    await db.execute(
        update(HeartbeatRun)
        .where(HeartbeatRun.run_id == one)
        .values(started_at=now - timedelta(hours=5), ends_by=now + timedelta(hours=19))
    )
    await set_calls(
        db, check_id, due=-timedelta(hours=3), called=-timedelta(hours=4, minutes=10)
    )
    assert await minute_pass(db) == [check_id]
