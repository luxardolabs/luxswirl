"""A whole-number field left blank on the job form takes the job type's default."""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.main import app
from app.models.job_model import Job
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _posted(db: AsyncSession, **fields: str) -> tuple[Response, Job | None]:
    """A network scan posted from the form with `fields`, and the job it made."""
    user = make_user(role="editor", username="blank-editor")
    agent = make_agent()
    db.add_all([user, agent])
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    form = {
        "job_type": "network_scan",
        "agent_id": str(agent.id),
        "priority": "0",
        "subnet": "192.0.2.0/30",
        "ports": "22",
        "timeout": "5",
        "max_concurrent": "50",
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as web:
        web.cookies.set(settings.security.session_cookie_name, session)
        answer = await web.post("/jobs/create", data=form | fields)
    return answer, await db.scalar(select(Job).where(Job.agent_id == agent.id))


@pytest.mark.parametrize("blank", ["", "  "])
async def test_a_blank_number_is_the_job_types_default(
    db: AsyncSession, blank: str
) -> None:
    answer, job = await _posted(db, max_concurrent=blank, timeout=blank)
    assert answer.status_code == 200, answer.text[:300]
    assert job is not None
    assert (job.params["max_concurrent"], job.params["timeout"]) == (100, 10)


async def test_a_number_sent_is_kept(db: AsyncSession) -> None:
    answer, job = await _posted(db)
    assert answer.status_code == 200, answer.text[:300]
    assert job is not None
    assert (job.params["max_concurrent"], job.params["timeout"]) == (50, 5)


async def test_a_zero_that_was_typed_is_refused(db: AsyncSession) -> None:
    answer, job = await _posted(db, max_concurrent="0")
    assert answer.status_code >= 400
    assert job is None
