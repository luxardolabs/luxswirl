"""A report's own timestamp on the wire: how each form an agent sends is read.

The agent sends its clock as an ISO-8601 UTC string. An older agent sends
`time.time()`, a number; a number, or a string that reads as a finite number, is
Unix seconds however large (`ReportTimestamp`), since pydantic would read one
past 2e10 as milliseconds and judge a clock centuries ahead as a 1970 one. A
number no time can hold is refused 422, as a plain datetime field refused it,
and no stamp, however hostile, is answered 500 or touches another agent.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.clock_lead import clock_refusing
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.base_schema import BaseSchema
from app.schemas.check_result_schema import ReportTimestamp
from app.services.core.agent_core_service import AgentCoreService
from fixtures.agent_reports import stored_clock_lead
from fixtures.factories import make_agent, make_check
from httpx import ASGITransport, AsyncClient
from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


# -- The report's timestamp on the wire ----------------------------------------


async def _post_report(
    client: AsyncClient, db: AsyncSession, stamp: Any, result_at: datetime
) -> tuple[Any, UUID]:
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    resp = await client.post(
        "/api/v1/agent/reports",
        json={
            "agent_id": str(agent.id),
            "timestamp": stamp,
            "checks": [
                {
                    "timestamp": result_at.isoformat(),
                    "success": True,
                    "latency_ms": 5.0,
                    "check_id": str(check.id),
                    "display_name": "probe",
                    "check_type": "ping",
                    "target": "192.0.2.10",
                }
            ],
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    return resp, agent.id


async def test_a_numeric_report_stamp_is_unix_seconds_past_2e10_too(
    client: AsyncClient, db: AsyncSession
) -> None:
    """An older agent sends `time.time()`. A number is seconds however large:
    a clock set to the year 2700 is REFUSING, not read as milliseconds into
    1970 and judged right."""
    far = utc_now().replace(year=2700)

    resp, agent_id = await _post_report(client, db, far.timestamp(), far)

    assert resp.status_code == 202, resp.text
    assert clock_refusing(await stored_clock_lead(db, agent_id))


async def test_a_numeric_report_stamp_two_minutes_ahead_is_fast(
    client: AsyncClient, db: AsyncSession
) -> None:
    resp, agent_id = await _post_report(
        client, db, (utc_now() + timedelta(minutes=2)).timestamp(), utc_now()
    )

    assert resp.status_code == 202, resp.text
    lead = await stored_clock_lead(db, agent_id)
    assert lead is not None and 118 <= lead <= 120


async def test_an_iso_report_stamp_from_the_year_2700_is_refusing(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Control: the form the agent sends now."""
    far = utc_now().replace(year=2700)

    resp, agent_id = await _post_report(client, db, far.isoformat(), far)

    assert resp.status_code == 202, resp.text
    assert clock_refusing(await stored_clock_lead(db, agent_id))


async def test_a_numeric_report_stamp_no_time_can_hold_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    resp, _ = await _post_report(client, db, 1e300, utc_now())

    assert resp.status_code == 422, resp.text


class _ParsedTimestamp(BaseSchema):
    timestamp: ReportTimestamp = Field(None)


class _PlainTimestamp(BaseSchema):
    timestamp: datetime | None = Field(None)


def _parsed(model: type[BaseSchema], value: Any) -> Any:
    try:
        return model.model_validate({"timestamp": value}).timestamp
    except ValidationError:
        return "422"


@pytest.mark.parametrize(
    ("value", "year"),
    [("26000000000", 2793), ("1700000000", 2023), (26_000_000_000, 2793)],
    ids=["string-past-2e10", "string-now", "number-past-2e10"],
)
def test_a_numeric_report_stamp_is_unix_seconds_as_a_string_too(
    value: Any, year: int
) -> None:
    parsed = _parsed(_ParsedTimestamp, value)

    assert isinstance(parsed, datetime) and parsed.year == year, parsed


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), float("-inf"), 1e300, -1e300],
    ids=["nan", "inf", "-inf", "1e300", "-1e300"],
)
def test_a_number_no_time_can_hold_was_refused_before_as_now(value: float) -> None:
    """No report a plain datetime field took is refused now."""
    assert _parsed(_ParsedTimestamp, value) == "422"
    assert _parsed(_PlainTimestamp, value) == "422"


_NOW_S = utc_now().timestamp()


@pytest.mark.parametrize(
    "value",
    [
        _NOW_S,
        int(_NOW_S),
        _NOW_S + 120,
        -1e9,
        0,
        datetime.now(UTC).isoformat(),
        datetime.now(UTC).replace(tzinfo=None).isoformat(),
    ],
    ids=[
        "float-now",
        "int-now",
        "float+2min",
        "negative",
        "zero",
        "iso-utc",
        "iso-naive",
    ],
)
def test_old_and_new_agents_stamps_read_as_before(value: Any) -> None:
    """Below 2e10, an older agent's `time.time()` and a newer agent's ISO
    stamp read as a plain datetime field reads them."""
    new = _parsed(_ParsedTimestamp, value)
    old = _parsed(_PlainTimestamp, value)
    assert isinstance(new, datetime) and isinstance(old, datetime), (new, old)
    delta = new.replace(tzinfo=new.tzinfo or UTC) - old.replace(
        tzinfo=old.tzinfo or UTC
    )
    assert abs(delta.total_seconds()) < 1


def test_a_bool_report_stamp_reads_as_a_plain_datetime_field_reads_it() -> None:
    assert _parsed(_ParsedTimestamp, True) == _parsed(_PlainTimestamp, True)


# -- Hostile report stamps over the wire --------------------------------------


@pytest_asyncio.fixture
async def client(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


HOSTILE_STAMPS: list[Any] = [
    float("inf"),
    float("-inf"),
    float("nan"),
    1e300,
    -1e300,
    2.6e10,  # read as milliseconds by pydantic
    -62135596800,  # datetime.min
    253402300799,  # datetime.max, in seconds
    "9999-12-31T23:59:59.999999-23:59",
    "0001-01-01T00:00:00+23:59",
    "9999-12-31T23:59:59",
    "garbage",
    "",
    True,
    [],
    {},
]


@pytest.mark.parametrize("stamp", HOSTILE_STAMPS, ids=[repr(v) for v in HOSTILE_STAMPS])
async def test_a_hostile_report_stamp_is_answered_and_touches_only_its_agent(
    client: AsyncClient, db: AsyncSession, stamp: Any
) -> None:
    """Accepted (202) or refused (422), never a 500, and no other agent's
    lead is written; a lead written for the sender reads as past the margin."""
    bystander = make_agent(approval_status="active")
    db.add(bystander)
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    check = make_check(agent_id=agent.id, interval_seconds=60)
    db.add(check)
    await db.flush()
    body = json.dumps(
        {
            "agent_id": str(agent.id),
            "timestamp": stamp,
            "checks": [
                {
                    "timestamp": utc_now().isoformat(),
                    "success": True,
                    "latency_ms": 5.0,
                    "check_id": str(check.id),
                    "display_name": "probe",
                    "check_type": "ping",
                    "target": "192.0.2.10",
                }
            ],
        },
        allow_nan=True,
    )

    resp = await client.post(
        "/api/v1/agent/reports",
        content=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )

    assert resp.status_code in (202, 422), (resp.status_code, resp.text)
    assert await stored_clock_lead(db, bystander.id) is None
    if resp.status_code == 202:
        lead = await stored_clock_lead(db, agent.id)
        assert lead is None or lead > 60
