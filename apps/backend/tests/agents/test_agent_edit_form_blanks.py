"""The agent edit form clears what it posts blank, and saves nothing it was not told.

A blank field is a setting taken back (the form shows the default beside it), and a
last tag removed is posted as a blank `tags`: a tag selects checks, so the agent must
stop being served them. A field the request does not carry is left as it is.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from html.parser import HTMLParser

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.agent_model import Agent
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HX = {"HX-Request": "true"}
SETTINGS: dict[str, str | int | float] = {
    "hostname": "old-host",
    "heartbeat_interval": 120,
    "check_sync_interval": 120,
    "report_interval": 60,
    "report_batch_size": 100,
    "report_max_files_per_batch": 7,
    "report_process_interval": 60,
    "report_max_queue_size": 200,
    "report_backpressure_threshold": 0.5,
    "max_concurrent_checks": 1,
    "watchdog_interval": 100,
    "watchdog_stall_threshold": 9,
    "log_level": "DEBUG",
}


@pytest_asyncio.fixture
async def editor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="editor")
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


class _EditForm(HTMLParser):
    """The edit form's fields as a browser posts them untouched."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}
        self.placeholders: dict[str, str] = {}
        self._inside = False
        self._select = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {key: value or "" for key, value in attrs}
        if tag == "form":
            self._inside = a.get("id") == "agent-edit-form"
        if not self._inside:
            return
        if tag == "input" and a.get("name"):
            self.fields[a["name"]] = a.get("value", "")
            self.placeholders[a["name"]] = a.get("placeholder", "")
        elif tag == "select":
            self._select = a["name"]
            self.fields[self._select] = ""
        elif tag == "option" and "selected" in a:
            self.fields[self._select] = a["value"]

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._inside = False


async def _form(editor: AsyncClient, agent: Agent) -> _EditForm:
    page = await editor.get(f"/agents/{agent.id}/edit-form", headers=HX)
    assert page.status_code == 200, page.text[:300]
    form = _EditForm()
    form.feed(page.text)
    return form


async def _save(editor: AsyncClient, agent: Agent, data: dict[str, str]) -> Response:
    return await editor.patch(f"/agents/{agent.id}", data=data, headers=HX)


async def _stored(db: AsyncSession, agent: Agent) -> dict[str, object]:
    await db.flush()
    await db.refresh(agent)
    return {name: getattr(agent, name) for name in SETTINGS}


@pytest.mark.parametrize("field", list(SETTINGS))
async def test_a_field_posted_blank_is_cleared(
    db: AsyncSession, editor: AsyncClient, field: str
) -> None:
    agent = await _agent(db, **SETTINGS)
    form = (await _form(editor, agent)).fields
    assert form[field] == str(SETTINGS[field])

    resp = await _save(editor, agent, {**form, field: ""})

    assert resp.status_code == 200, resp.text
    assert await _stored(db, agent) == {**SETTINGS, field: None}


async def test_a_field_not_posted_is_left_as_it_is(
    db: AsyncSession, editor: AsyncClient
) -> None:
    agent = await _agent(db, tags=["prod"], **SETTINGS)

    resp = await _save(editor, agent, {"agent_name": "renamed"})

    assert resp.status_code == 200, resp.text
    assert await _stored(db, agent) == SETTINGS
    assert (agent.agent_name, agent.tags) == ("renamed", ["prod"])


async def test_removing_the_last_tag_ends_the_checks_it_selected(
    db: AsyncSession, editor: AsyncClient
) -> None:
    owner = await _agent(db)
    agent = await _agent(db, tags=["prod-db"])
    check = make_check(
        agent_id=owner.id,
        assignment_mode="replicate",
        agent_selector={"tags": ["prod-db"]},
    )
    db.add(check)
    await db.flush()
    before = await AgentAssignmentCoreService.get_checks_for_agent(db, agent)
    assert [c.id for c in before] == [check.id]

    resp = await _save(
        editor, agent, {**(await _form(editor, agent)).fields, "tags": ""}
    )

    assert resp.status_code == 200, resp.text
    await db.refresh(agent)
    assert not agent.tags
    assert await AgentAssignmentCoreService.get_checks_for_agent(db, agent) == []


async def test_an_editor_cannot_take_an_agent_from_a_synthetic_check_by_its_last_tag(
    db: AsyncSession, editor: AsyncClient
) -> None:
    owner = await _agent(db)
    agent = await _agent(db, tags=["browsers"])
    db.add(
        make_check(
            agent_id=owner.id,
            check_type="synthetic",
            assignment_mode="replicate",
            agent_selector={"tags": ["browsers"]},
        )
    )
    await db.flush()

    resp = await _save(
        editor, agent, {**(await _form(editor, agent)).fields, "tags": ""}
    )

    assert resp.status_code == 403, resp.text
    await db.refresh(agent)
    assert agent.tags == ["browsers"]


async def test_a_name_once_given_cannot_be_cleared(
    db: AsyncSession, editor: AsyncClient
) -> None:
    agent = await _agent(db, agent_name="edge-1")
    form = (await _form(editor, agent)).fields

    resp = await _save(editor, agent, {**form, "agent_name": " "})

    assert resp.status_code == 400, resp.text
    assert "Agent name is required" in resp.headers["hx-trigger"]
    await db.refresh(agent)
    assert agent.agent_name == "edge-1"


@pytest.mark.parametrize("tags", [None, []])
async def test_the_form_saved_untouched_changes_no_setting(
    db: AsyncSession, editor: AsyncClient, tags: list[str] | None
) -> None:
    agent = await _agent(db, agent_name=None, hostname=None, tags=tags)
    form = await _form(editor, agent)
    server = settings.server
    assert form.placeholders["heartbeat_interval"] == str(
        server.default_heartbeat_interval
    )
    assert form.placeholders["check_sync_interval"] == str(
        server.default_check_sync_interval
    )

    resp = await _save(editor, agent, form.fields)

    assert resp.status_code == 200, resp.text
    assert await _stored(db, agent) == dict.fromkeys(SETTINGS)
    assert (agent.agent_name, agent.tags) == (None, tags)
