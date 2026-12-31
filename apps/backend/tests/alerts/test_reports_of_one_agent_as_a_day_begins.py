"""Two reports of one agent at once, one with the first result of a day.

That result makes the day's chunk of `check_results`, whose foreign keys keep every
write of `agents` out until its report commits. The other report writes the agent's row
too, and both write what the agent says of its backlog: neither may wait for the other
in a circle, or the database ends one of them.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.crud.alert_decision_crud import AlertDecisionCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.models.agent_model import Agent
from app.models.alert_decision_model import AlertDecisionQueue
from app.models.check_result_model import CheckResult
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Scene, make_scene
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

# Long enough for the other report to make its chunk, or to wait where it must.
PAUSE = 1.5
FINISH = 30
LIVE, STORED = "live", "stored"


def _report(
    scene: Scene, *stamps: datetime, stored: bool, ahead: timedelta = timedelta(0)
) -> AgentReportSubmission:
    return AgentReportSubmission.model_validate(
        {
            "agent_id": str(scene.agents[0].id),
            "timestamp": (utc_now() + ahead).isoformat(),
            "stored": stored,
            "stored_left": True,
            "late_through": None,
            "checks": [
                {
                    "result_id": str(uuid4()),
                    "timestamp": at.isoformat(),
                    "success": True,
                    "latency_ms": 5.0,
                    "check_id": str(scene.check.id),
                    "display_name": scene.check.display_name,
                    "check_type": "ping",
                    "target": "192.0.2.10",
                }
                for at in stamps
            ],
        }
    )


@pytest.mark.parametrize("writes", ["key-used", "clock-ahead", "result-refused"])
async def test_the_first_result_of_a_day_beside_another_report(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    writes: str,
) -> None:
    async with worker_db() as db, db.begin():
        scene = await make_scene(db)
    now = utc_now()

    async def send(name: str, report: AgentReportSubmission) -> int:
        async with worker_db() as db, db.begin():
            db.info["report"] = name
            answer = await CheckResultCoreService.process_agent_submission(
                db, report, verified_key_hash=None
            )
        stored: int = answer["results_processed"]
        return stored

    # The live report's day has its chunk already.
    await send("before", _report(scene, now - timedelta(seconds=2), stored=False))
    backlog_said, chunk_made = asyncio.Event(), asyncio.Event()
    say, insert = (
        AlertDecisionCRUD.more_to_follow,
        CheckResultCRUD.bulk_insert_idempotent,
    )

    async def said(db: AsyncSession, *args: Any) -> None:
        await say(db, *args)
        if db.info["report"] == LIVE:
            backlog_said.set()
            await asyncio.wait([asyncio.create_task(chunk_made.wait())], timeout=PAUSE)

    async def inserted(db: AsyncSession, rows: Any) -> Any:
        stored = await insert(db, rows)
        if db.info["report"] == STORED:
            chunk_made.set()
        return stored

    monkeypatch.setattr(AlertDecisionCRUD, "more_to_follow", staticmethod(said))
    monkeypatch.setattr(
        CheckResultCRUD, "bulk_insert_idempotent", staticmethod(inserted)
    )
    refused = [now + timedelta(hours=1)] if writes == "result-refused" else []
    ahead = timedelta(minutes=2 if writes == "clock-ahead" else 0)

    async def stored_report() -> int:
        await backlog_said.wait()
        old = _report(scene, now - timedelta(days=9), stored=True, ahead=ahead)
        return await send(STORED, old)

    async with asyncio.timeout(FINISH):
        ended = await asyncio.gather(
            send(LIVE, _report(scene, now, *refused, stored=False, ahead=ahead)),
            stored_report(),
            return_exceptions=True,
        )
    assert ended == [1, 1]

    async with worker_db() as db:
        agent = await db.get_one(Agent, scene.agents[0].id)
        assert await db.scalar(select(func.count()).select_from(CheckResult)) == 3
        assert (
            await db.scalar(select(func.count()).select_from(AlertDecisionQueue)) == 3
        )
    assert agent.api_key_last_used is not None
    assert (agent.clock_ahead_seconds is not None) == (writes == "clock-ahead")
    assert agent.future_refused_count == len(refused)
