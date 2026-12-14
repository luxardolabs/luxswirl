"""The web check forms answer a name the agent's other check has with a 409
toast naming it, and the clone form suggests a name the agent has free."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from urllib.parse import unquote

import httpx
import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.check_model import Check
from app.services.core.auth_core_service import AuthCoreService
from app.services.views.checks_view_service import ChecksViewService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


async def _two_checks(db: AsyncSession) -> tuple[Check, Check]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    a = make_check(agent_id=agent.id, display_name="adv-a", check_type="ping")
    b = make_check(agent_id=agent.id, display_name="adv-b", check_type="ping")
    db.add_all([a, b])
    await db.flush()
    return a, b


def _form(check: Check, name: str) -> dict[str, str]:
    return {
        "agent_id": str(check.agent_id),
        "check_type": "ping",
        "display_name": name,
        "target": "127.0.0.1",
        "interval": "60",
        "timeout_seconds": "10",
        "retry_attempts": "0",
        "retry_interval_seconds": "30",
        "assignment_mode": "manual",
    }


def _toast(response: httpx.Response) -> str:
    raw = response.headers.get("HX-Trigger", "")
    try:
        return json.dumps(json.loads(unquote(raw)))
    except ValueError:
        return raw


async def test_web_forms_answer_a_taken_name_with_a_409_toast(
    db: AsyncSession, web: AsyncClient
) -> None:
    a, b = await _two_checks(db)
    hx = {"HX-Request": "true"}
    taken = {
        "create": await web.post("/checks/create", data=_form(a, "adv-a"), headers=hx),
        "update": await web.post(
            f"/checks/{b.id}/update", data=_form(b, "adv-a"), headers=hx
        ),
        "clone": await web.post(
            f"/checks/{a.id}/clone", data=_form(a, "adv-b"), headers=hx
        ),
    }
    # Red: each is a 409 whose toast names the taken name.
    assert {k: r.status_code for k, r in taken.items()} == dict.fromkeys(taken, 409), {
        k: (r.status_code, r.text[:200], dict(r.headers)) for k, r in taken.items()
    }
    unexplained = {
        k: _toast(r) for k, r in taken.items() if "already has a check" not in _toast(r)
    }
    assert unexplained == {}
    # Green control: free names go through.
    free = await web.post("/checks/create", data=_form(a, "adv-free"), headers=hx)
    assert free.status_code == 200, free.text[:300]
    count = (
        await db.execute(
            select(func.count()).select_from(Check).where(Check.agent_id == a.agent_id)
        )
    ).scalar_one()
    assert count == 3


async def test_the_clone_form_suggests_a_name_the_agent_has_free(
    db: AsyncSession,
) -> None:
    a, _ = await _two_checks(db)
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "app": app,
            "router": app.router,
            "query_string": b"",
            "scheme": "https",
            "server": ("test", 443),
        }
    )
    # A first clone's suggestion is the name with -clone.
    ctx = await ChecksViewService.build_clone_form_context(db, request, admin, a.id)
    assert ctx["suggested_name"] == "adv-a-clone"
    db.add(make_check(agent_id=a.agent_id, display_name="adv-a-clone"))
    await db.flush()
    # Once the first clone exists, the suggestion is numbered, as bulk names
    # are, so the form submitted as suggested is taken.
    ctx = await ChecksViewService.build_clone_form_context(db, request, admin, a.id)
    assert ctx["suggested_name"] == "adv-a-clone (2)"
