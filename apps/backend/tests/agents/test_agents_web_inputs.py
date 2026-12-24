"""The web agent pages: a viewer reaches no write, a shown key is not cached,
and a reason for a reject, pause or disable is held to what its column
stores (a long or NUL reason is refused, never a 500).
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.agent_model import Agent
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HX = {"HX-Request": "true"}


async def _client(db: AsyncSession, role: str) -> AsyncClient:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    # raise_app_exceptions=False: a 500 is read as a status, not a raised error.
    c = AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    )
    c.cookies.set(settings.security.session_cookie_name, token)
    return c


@pytest_asyncio.fixture
async def viewer(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    c = await _client(db, "viewer")
    async with c:
        yield c


@pytest_asyncio.fixture
async def editor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    c = await _client(db, "editor")
    async with c:
        yield c


@pytest_asyncio.fixture
async def admin(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    c = await _client(db, "admin")
    async with c:
        yield c


async def _agent(db: AsyncSession, **kw) -> Agent:
    agent = make_agent(**kw)
    db.add(agent)
    await db.flush()
    return agent


async def _fresh(db: AsyncSession, agent_id) -> Agent:
    await db.flush()
    db.expire_all()
    return await db.scalar(select(Agent).where(Agent.id == agent_id))


# ---- Controls -------------------------------------------------------------

WRITES = [
    ("POST", "/agents/{id}/approve-web"),
    ("POST", "/agents/{id}/reject-web"),
    ("POST", "/agents/{id}/pause-web"),
    ("POST", "/agents/{id}/resume-web"),
    ("POST", "/agents/{id}/disable-web"),
    ("POST", "/agents/{id}/enable-web"),
    ("POST", "/agents/{id}/archive-web"),
    ("POST", "/agents/{id}/restore-web"),
    ("POST", "/agents/{id}/force-reload"),
    ("POST", "/agents/{id}/generate-key-web"),
    ("POST", "/agents/{id}/regenerate-key-web"),
    ("DELETE", "/agents/{id}/revoke-key-web"),
    ("PATCH", "/agents/{id}"),
    ("DELETE", "/agents/{id}"),
    ("GET", "/agents/{id}/delete-impact"),
]


@pytest.mark.parametrize(("method", "path"), WRITES)
async def test_control_viewer_refused_on_every_editor_route(
    db, viewer, method, path
) -> None:
    agent = await _agent(db, approval_status="pending", tags=["x"])
    before = (agent.approval_status, agent.api_key_hash, agent.agent_name)
    resp = await viewer.request(
        method,
        path.format(id=agent.id),
        data={"agent_name": "renamed", "confirm_name": agent.agent_name},
        headers=HX,
    )
    # The web surface refuses a non-editor by redirecting home (require_editor_web),
    # an htmx request by HX-Redirect.
    assert resp.status_code == 204, (method, path, resp.status_code)
    assert "editor_required" in resp.headers.get("hx-redirect", "")
    fresh = await _fresh(db, agent.id)
    assert (fresh.approval_status, fresh.api_key_hash, fresh.agent_name) == before


async def test_control_generated_key_is_not_cacheable(db, editor) -> None:
    agent = await _agent(db)
    resp = await editor.post(f"/agents/{agent.id}/regenerate-key-web", headers=HX)
    assert resp.status_code == 200, resp.text[:300]
    assert "no-store" in resp.headers.get("cache-control", "")


async def test_control_non_numeric_interval_refused_4xx(db, editor) -> None:
    agent = await _agent(db)
    resp = await editor.patch(
        f"/agents/{agent.id}",
        data={"agent_name": agent.agent_name, "heartbeat_interval": "abc"},
        headers=HX,
    )
    assert 400 <= resp.status_code < 500, (resp.status_code, resp.text[:300])


async def test_control_pause_with_short_reason_passes(db, editor) -> None:
    agent = await _agent(db)
    resp = await editor.post(
        f"/agents/{agent.id}/pause-web", params={"reason": "maint"}, headers=HX
    )
    assert resp.status_code == 200, resp.text[:300]
    assert (await _fresh(db, agent.id)).status_reason == "maint"


async def test_control_agents_page_ordinary_page_number(db, viewer) -> None:
    await _agent(db)
    resp = await viewer.get("/agents", params={"page": 2})
    assert resp.status_code == 200, resp.status_code


# ---- Probes ---------------------------------------------------------------


@pytest.mark.parametrize("route", ["pause-web", "disable-web", "reject-web"])
async def test_status_reason_over_column_is_refused_not_500(db, editor, route) -> None:
    """The web's `reason` query param is unbounded and unvalidated; the admin
    API holds the same field to StorableText(max 500), the column's width."""
    status = "pending" if route == "reject-web" else "active"
    agent = await _agent(db, approval_status=status)
    resp = await editor.post(
        f"/agents/{agent.id}/{route}", params={"reason": "r" * 600}, headers=HX
    )
    assert resp.status_code < 500, (route, resp.status_code, resp.text[:300])


async def test_status_reason_with_nul_is_refused_not_500(db, editor) -> None:
    agent = await _agent(db)
    resp = await editor.post(
        f"/agents/{agent.id}/pause-web", params={"reason": "a\x00b"}, headers=HX
    )
    assert resp.status_code < 500, (resp.status_code, resp.text[:300])


async def test_agents_page_huge_page_number_not_500(db, viewer) -> None:
    """`page` has no upper bound on /agents (the admin API caps it at
    MAX_PAGE): any signed-in viewer gets a 500 from an OFFSET overflow."""
    await _agent(db)
    resp = await viewer.get("/agents", params={"page": 10**17})
    assert resp.status_code < 500, (resp.status_code, resp.text[:300])
