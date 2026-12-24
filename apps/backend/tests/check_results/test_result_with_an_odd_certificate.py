"""A result is stored whatever shape its response metrics have: the certificate in
them is only read, and one refused result can be the outage nobody hears of."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_result_model import CheckResult
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "response",
    [
        None,
        5,
        "x",
        ["ssl_certificate"],
        {"ssl_certificate": None},
        {"ssl_certificate": "x"},
        {"ssl_certificate": ["x"]},
        {"ssl_certificate": {"expiration_date": 5}},
        {"ssl_certificate": {"expiration_date": "2099-01-01T00:00:00+00:00"}},
    ],
)
async def test_a_failing_result_is_stored_whatever_its_response(
    db: AsyncSession, response: Any
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    submission = AgentReportSubmission.model_validate(
        {
            "agent_id": str(agent.id),
            "timestamp": utc_now().isoformat(),
            "checks": [
                {
                    "check_id": str(check.id),
                    "display_name": "d",
                    "check_type": "http",
                    "target": "https://example.com",
                    "timestamp": utc_now().isoformat(),
                    "success": False,
                    "error": "down",
                    "metrics": {"response": response},
                }
            ],
        }
    )

    await CheckResultCoreService.process_agent_submission(
        db, submission, verified_key_hash=agent.api_key_hash
    )

    stored = (
        await db.scalars(select(CheckResult).where(CheckResult.check_id == check.id))
    ).all()
    assert [result.success for result in stored] == [False]
