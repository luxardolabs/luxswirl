"""The agents page shows an approver what they approve, and a rejected agent.

A pending agent chose its own tags, and a check placed by tag runs on it from its
approval, so its card shows them and how many checks they select. A rejected agent
is listed with its own filter, with the actions its status allows.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from html import unescape

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.agent_model import Agent
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HX = {"HX-Request": "true"}


@pytest_asyncio.fixture
async def admin(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, token)
        yield client


async def _agent(db: AsyncSession, **kw: object) -> Agent:
    agent = make_agent(**kw)
    db.add(agent)
    await db.flush()
    return agent


async def _page(admin: AsyncClient, **params: str | int) -> str:
    resp = await admin.get("/agents", params=params)
    assert resp.status_code == 200, resp.text[:300]
    return resp.text


def _tight(html: str) -> str:
    return re.sub(r">\s+|\s+<", lambda found: found[0].strip(), html)


def _card(page: str, agent: Agent) -> str:
    card = page.split(f'id="pending-agent-{agent.id}"', 1)[1]
    return card.split("Active Agents Section", 1)[0]


async def test_a_pending_card_shows_its_tags_and_the_checks_they_select(
    db: AsyncSession, admin: AsyncClient
) -> None:
    owner = await _agent(db)
    pending = await _agent(
        db, agent_name=None, approval_status="pending", tags=["prod-db", "eu"]
    )
    by_tag = {"assignment_mode": "replicate", "agent_selector": {"tags": ["prod-db"]}}
    db.add_all(
        [
            make_check(agent_id=owner.id, display_name="a", **by_tag),
            make_check(
                agent_id=owner.id,
                display_name="b",
                **{**by_tag, "assignment_mode": "distribute"},
            ),
            make_check(agent_id=owner.id, display_name="off", enabled=False, **by_tag),
            make_check(
                agent_id=owner.id,
                display_name="other",
                assignment_mode="replicate",
                agent_selector={"tags": ["us"]},
            ),
            make_check(agent_id=owner.id, display_name="manual"),
        ]
    )
    await db.flush()

    card = _card(await _page(admin), pending)

    assert ">prod-db</span>" in _tight(card)
    assert ">eu</span>" in _tight(card)
    assert "Approving lets it run 2 checks" in card
    approved = await admin.post(f"/agents/{pending.id}/approve-web", headers=HX)
    assert approved.status_code == 200, approved.text
    await db.refresh(pending)
    served = await AgentAssignmentCoreService.get_reportable_checks(db, pending)
    assert sorted(check.display_name for check in served if check.enabled) == ["a", "b"]


async def test_a_pending_card_that_selects_no_check_says_nothing_of_any(
    db: AsyncSession, admin: AsyncClient
) -> None:
    pending = await _agent(db, approval_status="pending", tags=["x"])

    card = _card(await _page(admin), pending)

    assert ">x</span>" in _tight(card)
    assert "Approving lets it run" not in card


async def test_a_pending_agents_tags_are_escaped_and_none_is_cut(
    db: AsyncSession, admin: AsyncClient
) -> None:
    tags = ["<img src=x onerror=alert(1)>", *(f"t{n}" for n in range(98)), "last"]
    pending = await _agent(db, approval_status="pending", tags=tags)

    card = _card(await _page(admin), pending)

    assert "<img src=x" not in card
    assert "&lt;img src=x" in card
    assert ">last</span>" in _tight(card)
    assert re.search(r"max-h-24 [^\"]*overflow-y-auto", card)


@pytest.mark.parametrize("hostname", ["edge-7", None])
async def test_a_nameless_pending_agent_is_headed_by_its_hostname_or_id(
    db: AsyncSession, admin: AsyncClient, hostname: str | None
) -> None:
    pending = await _agent(
        db, agent_name=None, hostname=hostname, approval_status="pending"
    )

    card = _card(await _page(admin), pending)

    heading = card.split("</h3>", 1)[0].rsplit(">", 1)[1].strip()
    assert heading == (hostname or str(pending.id))


async def test_every_time_range_offered_is_answered(
    db: AsyncSession, admin: AsyncClient
) -> None:
    chooser = re.search(
        r'<select[^>]*name="hours".*?</select>', await _page(admin), re.DOTALL
    )
    assert chooser is not None
    offered = re.findall(r'<option value="(\d+)"', chooser[0])
    assert offered == ["1", "4", "8", "24"]
    for hours in offered:
        await _page(admin, hours=hours)


async def test_a_rejected_agent_is_listed_by_its_own_filter(
    db: AsyncSession, admin: AsyncClient
) -> None:
    rejected = await _agent(db, hostname="turned-away", approval_status="rejected")
    archived = await _agent(db, approval_status="archived")
    active = await _agent(db)

    async def listed(**params: str) -> set[object]:
        page = await _page(admin, **params)
        return {a.id for a in (rejected, archived, active) if str(a.id) in page}

    assert await listed() == {active.id}
    assert await listed(archived="true") == {archived.id}
    assert await listed(rejected="true") == {rejected.id}
    assert await listed(rejected="true", search="turned") == {rejected.id}
    assert await listed(rejected="true", archived="true") == {rejected.id, archived.id}


async def test_a_rejected_agents_card_and_panel_offer_what_its_status_allows(
    db: AsyncSession, admin: AsyncClient
) -> None:
    rejected = await _agent(
        db,
        approval_status="rejected",
        status_reason="unknown host",
        api_key_hash=None,
    )
    base = f"/agents/{rejected.id}"

    page = await _page(admin, rejected="true")
    panel = await admin.get(f"{base}/edit-form", headers=HX)

    assert f"{base}/edit-form" in page
    # No key is made for an agent that is not approved.
    assert f"{base}/generate-key-web" not in page
    assert panel.status_code == 200, panel.text[:300]
    assert f"{base}/approve-web" in panel.text
    assert "unknown host" in panel.text
    for refused in ("reject", "pause", "disable", "archive", "enable"):
        assert f"{base}/{refused}-web" not in panel.text
    approved = await admin.post(f"{base}/approve-web", headers=HX)
    assert approved.status_code == 200, approved.text


@pytest.mark.parametrize(("key", "status"), [(None, "None"), ("hash", "Active")])
async def test_the_key_panel_says_whether_there_is_a_key(
    db: AsyncSession, admin: AsyncClient, key: str | None, status: str
) -> None:
    agent = await _agent(db, agent_name=None, hostname="edge-7", api_key_hash=key)

    resp = await admin.get(f"/agents/{agent.id}/key-management-panel", headers=HX)

    assert resp.status_code == 200, resp.text[:300]
    shown = resp.text.split("Agent-Specific Key Status", 1)[1].split("Last Used", 1)[0]
    assert re.findall(r">(Active|None)<", shown) == [status]
    assert ">edge-7</h3>" in resp.text


def _approve_url(html: str, agent: Agent) -> str:
    """The address the page's own Approve button posts to."""
    found = re.search(rf'"([^"]*/agents/{agent.id}/approve-web[^"]*)"', html)
    assert found is not None
    return unescape(found[1])


@pytest.mark.parametrize("where", ["card", "panel"])
async def test_an_approval_holds_for_the_tags_the_page_showed(
    db: AsyncSession, admin: AsyncClient, where: str
) -> None:
    """A pending agent's heartbeat may change its tags after the page was drawn:
    the approver did not see those, so the approval is refused until they have."""
    pending = await _agent(db, approval_status="pending", tags=["eu", "lab"])

    async def shown() -> str:
        if where == "card":
            return _approve_url(_card(await _page(admin), pending), pending)
        panel = await admin.get(f"/agents/{pending.id}/edit-form", headers=HX)
        assert panel.status_code == 200, panel.text[:300]
        return _approve_url(panel.text, pending)

    stale = await shown()
    pending.tags = ["eu", "prod-db"]
    await db.flush()

    refused = await admin.post(stale, headers=HX)
    await db.refresh(pending)
    assert (refused.status_code, pending.approval_status) == (422, "pending")
    assert "tags changed" in refused.text + str(refused.headers)

    pending.tags = ["prod-db", "eu"]
    await db.flush()
    approved = await admin.post(await shown(), headers=HX)
    await db.refresh(pending)
    assert (approved.status_code, pending.approval_status) == (200, "active")
