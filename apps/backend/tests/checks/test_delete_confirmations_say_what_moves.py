"""Every delete confirmation in the web says how many dependents move, and where to."""

from __future__ import annotations

import html
import re
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from app.background.maintenance_handlers import bulk_check_delete
from app.core.config import settings
from app.main import app
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def editor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        cookies={settings.security.session_cookie_name: token},
    ) as client:
        yield client


async def _site(db: AsyncSession) -> dict[str, Check]:
    """core <- `edge` (on an agent of its own) <- two VMs."""
    one, two = make_agent(), make_agent()
    db.add_all([one, two])
    await db.flush()
    made: dict[str, Check] = {}
    for name, agent, parent in (
        ("core <1>", one, None),
        ("edge", two, "core <1>"),
        ("vm-1", one, "edge"),
        ("vm-2", one, "edge"),
    ):
        check = make_check(
            agent_id=agent.id,
            display_name=name,
            depends_on_check_id=made[parent].id if parent else None,
        )
        db.add(check)
        await db.flush()
        made[name] = check
    return made


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", page)).split())


MOVE = "Dependents that move up: 2 to 'core <1>'."


async def test_the_check_panel(db: AsyncSession, editor: AsyncClient) -> None:
    checks = await _site(db)

    edge = await editor.get(f"/checks/{checks['edge'].id}")
    top = await editor.get(f"/checks/{checks['core <1>'].id}")
    leaf = await editor.get(f"/checks/{checks['vm-1'].id}")

    assert edge.status_code == top.status_code == leaf.status_code == 200
    assert f"{MOVE} Click again to delete." in _text(edge.text)
    assert "core <1>" not in edge.text
    assert "Dependents left with no parent: 1. Click again" in _text(top.text)
    assert "Click again to delete." not in _text(leaf.text)


async def test_the_agents_delete_form(db: AsyncSession, editor: AsyncClient) -> None:
    checks = await _site(db)

    owner = await editor.get(f"/agents/{checks['edge'].agent_id}/delete-impact")
    other = await editor.get(f"/agents/{checks['vm-1'].agent_id}/delete-impact")

    assert f"Other agents' checks depend on some of these. {MOVE}" in _text(owner.text)
    assert "left with no parent: 1." in _text(other.text)


async def _asked(client: AsyncClient, ids: list[UUID]) -> str:
    answer = await client.post(
        "/checks/bulk-delete-impact",
        data={
            "action": "delete",
            "select_all": "false",
            "check_ids": [str(check_id) for check_id in ids],
        },
    )
    assert answer.status_code == 200, answer.text[:300]
    return _text(answer.text)


async def test_a_bulk_delete(db: AsyncSession, editor: AsyncClient) -> None:
    checks = await _site(db)

    said = await _asked(editor, [checks["edge"].id])
    assert said == (
        f"Deletes 1 check and its history. {MOVE} Click Delete again to confirm."
    )
    assert "Dependents" not in await _asked(editor, [c.id for c in checks.values()])
    assert await db.scalar(select(func.count(MaintenanceJob.id))) == 0
    page = await editor.get("/dashboard")
    assert 'data-delete-impact="/checks/bulk-delete-impact"' in page.text

    await editor.post(
        "/checks/bulk-action",
        data={
            "action": "delete",
            "select_all": "false",
            "check_ids": str(checks["edge"].id),
        },
    )
    job = (await db.scalars(select(MaintenanceJob))).one()
    await bulk_check_delete.handle(db, job)
    assert job.progress["moved_up_count"] == 2
    assert job.progress["message"] == (
        "Deleted 1 of 1 check(s); 2 dependent(s) moved up"
    )
