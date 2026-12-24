"""An agent job made on the web records the signed-in user who made it."""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.main import app
from app.models.job_model import Job
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_a_job_made_on_the_web_records_who_made_it(db: AsyncSession) -> None:
    user = make_user(role="editor", username="ops-editor")
    agent = make_agent()
    db.add_all([user, agent])
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as web:
        web.cookies.set(settings.security.session_cookie_name, session)
        answer = await web.post(
            "/jobs/create",
            data={"job_type": "network_discover", "agent_id": str(agent.id)},
        )
    assert answer.status_code == 200, answer.text[:300]
    job = await db.scalar(select(Job).where(Job.agent_id == agent.id))
    assert job is not None
    assert job.created_by == "ops-editor"
