"""An outage of a check that several agents ran and one runs now: it began when it did, and
whoever is on it stays on it, whatever period it is read over."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.outages import MINUTE, admin_api
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)


async def _down(
    db: AsyncSession,
    down: timedelta,
    *,
    alone_for: timedelta,
    beside: bool = True,
) -> tuple[Check, datetime]:
    """Every ten minutes, down at one agent since `down` ago. Another ran it in turn with
    that one, and passed, until `alone_for` ago, when the check was given to the first."""
    now = utc_now()
    one, other = make_agent(), make_agent()
    db.add_all([one, other])
    await db.flush()
    check = make_check(
        agent_id=one.id, interval_seconds=600, assignment_mode=AssignmentMode.MANUAL
    )
    db.add(check)
    await db.flush()
    for n in range(6 * 24 * (down.days + 5)):
        at = now - n * 10 * MINUTE - 30 * SECOND
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=one.id,
                timestamp=at,
                success=now - at > down,
            )
        )
        if beside and now - at > alone_for:
            db.add(
                make_check_result(
                    check_id=check.id, agent_id=other.id, timestamp=at - 5 * MINUTE
                )
            )
    await db.flush()
    return check, now


async def _taken_on(db: AsyncSession, check: Check, ago: timedelta) -> None:
    then = utc_now() - ago
    db.add(
        OutageAcknowledgement(
            check_id=check.id,
            failed_at=then,
            acknowledged_at=then,
            acknowledged_by="ada",
        )
    )
    await db.flush()


async def _listed(db: AsyncSession, hours: int) -> dict[str, Any]:
    async with admin_api(db) as api:
        (outage,) = (await api.get("checks/outages", hours=hours))["outages"]
    return dict(outage)


@pytest.mark.parametrize("hours", [24, 72, 96, 168])
@pytest.mark.parametrize("alone_for", [5 * HOUR, 30 * HOUR])
@pytest.mark.parametrize("days", [3, 9, 20])
async def test_it_began_when_it_did_and_keeps_its_name(
    db: AsyncSession, days: int, alone_for: timedelta, hours: int
) -> None:
    """Within the longest list, before it, and before a start is looked for whatever that
    costs."""
    check, now = await _down(db, days * DAY, alone_for=alone_for)
    await _taken_on(db, check, (days - 1) * DAY)
    outage = await _listed(db, hours)
    lasted = now - datetime.fromisoformat(outage["started_at"])
    assert abs(lasted - days * DAY) < 20 * MINUTE, lasted
    assert outage["began_earlier"] is (days * 24 > hours)
    assert outage["acknowledgement"]["acknowledged_by"] == "ada"


@pytest.mark.parametrize("beside", [False, True])
async def test_whoever_is_on_it_is_told_to_the_next_who_presses(
    db: AsyncSession, beside: bool
) -> None:
    check, _ = await _down(db, 9 * DAY, alone_for=DAY, beside=beside)
    await _taken_on(db, check, 8 * DAY)
    outage = await _listed(db, 168)
    path = f"checks/{check.id}/outages/acknowledgement"
    began = {"started_at": outage["started_at"]}
    async with admin_api(db) as api:
        pressed = await api.send("POST", path, json=began)
        given_back = await api.send("DELETE", path, params=began)
    assert pressed.json()["data"]["acknowledged_by"] == "ada"
    assert given_back.status_code == 204, given_back.text
    assert (await _listed(db, 24))["acknowledgement"] is None
