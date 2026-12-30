"""An agent's parent check, set in the web's form, over the admin API and shown there."""

from __future__ import annotations

import re

import pytest
from agents.test_agent_edit_form_blanks import HX, _agent, _EditForm, editor
from api.test_admin_api_agents import client
from app.models.agent_model import Agent
from app.models.check_model import Check
from fixtures.envelope import api_body
from fixtures.factories import make_check
from fixtures.mcp_client import mcp_client
from httpx import AsyncClient
from mcp_server.test_mcp_agents import _token
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["client", "editor"]
pytestmark = pytest.mark.integration


async def _two(db: AsyncSession) -> tuple[Agent, Check, Check]:
    """An agent, a check of its own and one of another agent's."""
    site, home = await _agent(db, agent_name="site"), await _agent(db)
    own = make_check(agent_id=site.id, display_name="own")
    link = make_check(agent_id=home.id, display_name="link")
    db.add_all([own, link])
    await db.flush()
    return site, own, link


async def _form(client: AsyncClient, agent: Agent) -> tuple[str, dict[str, str]]:
    page = (await client.get(f"/agents/{agent.id}/edit-form", headers=HX)).text
    form = _EditForm()
    form.feed(page)
    return page, form.fields


async def test_the_form_offers_other_agents_checks_and_keeps_the_one_chosen(
    db: AsyncSession, editor: AsyncClient
) -> None:
    site, own, link = await _two(db)
    page, fields = await _form(editor, site)
    offered = re.findall(r'<option value="([0-9a-f-]{36})"', page)
    assert str(link.id) in offered and str(own.id) not in offered
    assert fields["depends_on_check_id"] == ""

    for chosen in (str(link.id), None, ""):
        if chosen is not None:
            fields["depends_on_check_id"] = chosen
        answer = await editor.patch(f"/agents/{site.id}", data=fields, headers=HX)
        assert answer.status_code == 200, answer.text
        await db.refresh(site)
        assert site.depends_on_check_id == (link.id if chosen != "" else None)
        _, fields = await _form(editor, site)
        assert fields["depends_on_check_id"] == str(site.depends_on_check_id or "")

    fields["depends_on_check_id"] = str(own.id)
    answer = await editor.patch(f"/agents/{site.id}", data=fields, headers=HX)
    assert answer.status_code == 422
    assert "runs on this agent alone" in str(answer.headers)


async def test_the_admin_api_sets_shows_and_clears_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    site, own, link = await _two(db)
    token = await _token(db, "editor", ["*"])
    client.headers["Authorization"] = f"Bearer {token}"
    path = f"/api/v1/admin/agents/{site.id}"
    changed = await client.patch(path, json={"depends_on_check_id": str(link.id)})
    assert changed.status_code == 200, changed.text
    assert api_body(changed)["depends_on_check_id"] == str(link.id)
    # A field left out is left alone.
    await client.patch(path, json={"hostname": "h"})
    assert api_body(await client.get(path))["depends_on_check_id"] == str(link.id)
    refused = await client.patch(path, json={"depends_on_check_id": str(own.id)})
    assert refused.status_code == 422
    cleared = await client.patch(path, json={"depends_on_check_id": None})
    assert api_body(cleared)["depends_on_check_id"] is None


async def test_a_refusal_names_no_check_the_token_may_not_read(
    db: AsyncSession, client: AsyncClient
) -> None:
    """Over the admin API and by an assistant, whose tokens reach agents alone."""
    site, own, _ = await _two(db)
    own.display_name = "secret-name"
    await db.flush()
    token = await _token(db, "editor", ["agents:read", "agents:write"])
    client.headers["Authorization"] = f"Bearer {token}"
    read = await client.get(f"/api/v1/admin/checks/{own.id}")
    assert read.status_code == 403
    changes = {"depends_on_check_id": str(own.id)}
    refused = await client.patch(f"/api/v1/admin/agents/{site.id}", json=changes)
    assert refused.status_code == 422
    async with mcp_client(token) as mcp:
        told = await mcp.refused(
            "update_agent", {"agent_id": str(site.id), "changes": changes}
        )
    for said in (refused.text, told):
        assert "runs on this agent alone" in said
        assert "secret-name" not in said


async def test_an_assistant_sets_it(db: AsyncSession) -> None:
    site, own, link = await _two(db)
    token = await _token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        changed = await mcp.call(
            "update_agent",
            {
                "agent_id": str(site.id),
                "changes": {"depends_on_check_id": str(link.id)},
            },
        )
        assert changed["depends_on_check_id"] == str(link.id)
        assert "runs on this agent alone" in await mcp.refused(
            "update_agent",
            {
                "agent_id": str(site.id),
                "changes": {"depends_on_check_id": str(own.id)},
            },
        )
