"""The first click on a bulk Delete says what the second one does, to whom may see it."""

from __future__ import annotations

import html
import re
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_handlers import bulk_check_delete
from app.core.config import settings
from app.main import app
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _client(db: AsyncSession, role: str) -> AsyncClient:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        cookies={settings.security.session_cookie_name: token},
    )


@pytest_asyncio.fixture
async def editor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    async with await _client(db, "editor") as client:
        yield client


@pytest.mark.parametrize("synthetic", [0, 2], ids=["control", "two-synthetic"])
async def test_the_count_it_says_is_the_count_it_deletes(
    db: AsyncSession, editor: AsyncClient, synthetic: int
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id, display_name=f"c{n}") for n in range(3)]
    for check in checks[:synthetic]:
        check.check_type = "synthetic"
    db.add_all(checks)
    await db.flush()
    form = {
        "action": "delete",
        "select_all": "false",
        "check_ids": [str(c.id) for c in checks],
    }
    page = await editor.post("/checks/bulk-delete-impact", data=form)
    said = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", page.text)).split())
    await editor.post("/checks/bulk-action", data=form)
    job = (await db.scalars(select(MaintenanceJob))).one()
    await bulk_check_delete.handle(db, job)
    deleted = job.progress["message"]
    assert f"Deleted {3 - synthetic} of 3" in deleted
    assert f"Deletes {3 - synthetic} check" in said, (said, deleted)


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_a_check_already_gone_is_not_counted(db: AsyncSession, role: str) -> None:
    """Deleted by somebody else since the page with its box was drawn."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id, display_name=f"c{n}") for n in range(2)]
    db.add_all(checks)
    await db.flush()
    form = {
        "action": "delete",
        "select_all": "false",
        "check_ids": [str(uuid4()), *(str(c.id) for c in checks)],
    }
    async with await _client(db, role) as web:
        page = await web.post("/checks/bulk-delete-impact", data=form)
    assert "Deletes 2 checks and their history." in " ".join(page.text.split())


async def test_a_viewer_learns_nothing_from_it(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    top = make_check(agent_id=agent.id, display_name="secret-top")
    db.add(top)
    await db.flush()
    mid = make_check(agent_id=agent.id, display_name="m", depends_on_check_id=top.id)
    db.add(mid)
    await db.flush()
    db.add(make_check(agent_id=agent.id, display_name="l", depends_on_check_id=mid.id))
    await db.flush()
    async with await _client(db, "viewer") as viewer:
        answer = await viewer.post(
            "/checks/bulk-delete-impact",
            data={"action": "delete", "select_all": "false", "check_ids": str(mid.id)},
        )
        panel = await viewer.get(f"/check/{mid.id}")
    assert answer.status_code != 200
    assert "secret-top" not in answer.text
    assert panel.status_code == 200
    assert "Click again to delete" not in panel.text


async def test_a_name_is_text_everywhere(db: AsyncSession, editor: AsyncClient) -> None:
    nasty = '"\'><img src=x onerror=alert(1)>{{7*7}}` x-init="alert(1)"'
    agent = make_agent()
    db.add(agent)
    await db.flush()
    top = make_check(agent_id=agent.id, display_name=nasty)
    db.add(top)
    await db.flush()
    mid = make_check(agent_id=agent.id, display_name="m", depends_on_check_id=top.id)
    db.add(mid)
    await db.flush()
    db.add(make_check(agent_id=agent.id, display_name="l", depends_on_check_id=mid.id))
    await db.flush()
    for page in (
        await editor.get(f"/check/{mid.id}"),
        await editor.post(
            "/checks/bulk-delete-impact",
            data={"action": "delete", "select_all": "false", "check_ids": str(mid.id)},
        ),
        await editor.get(f"/checks/{mid.id}/dependents"),
    ):
        assert page.status_code == 200, page.text[:200]
        assert "<img" not in page.text
        assert 'x-init="alert' not in page.text
