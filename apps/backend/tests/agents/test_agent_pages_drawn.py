"""The agents' pages keep what their look must not change: the fields the edit form
posts, the word of each approval, the buttons an agent's status allows and that the
page loads again after them, and the hooks the scripts read."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from app.web.templates import templates
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

SCRIPTS = Path(__file__).resolve().parents[2] / "app" / "static" / "js"
POSTED = {
    "agent_name",
    "hostname",
    "heartbeat_interval",
    "check_sync_interval",
    "depends_on_check_id",
    "report_interval",
    "report_batch_size",
    "report_process_interval",
    "report_max_files_per_batch",
    "report_max_queue_size",
    "report_backpressure_threshold",
    "max_concurrent_checks",
    "log_level",
    "watchdog_interval",
    "watchdog_stall_threshold",
    "tags",
}
BUTTONS = {
    "pending": {"approve", "reject"},
    "active": {"pause", "disable", "archive"},
    "paused": {"resume", "archive"},
    "disabled": {"enable", "archive"},
    "rejected": {"approve"},
    "archived": {"restore"},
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


def _macro(call: str, **values: object) -> str:
    name = call.split("(")[0]
    source = f"{{% from 'macros/agents.html' import {name} %}}{{{{ {call} }}}}"
    return templates.env.from_string(source).render(**values)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "word", "is_state"),
    [
        ("paused", "Paused", True),
        ("disabled", "Disabled", True),
        ("active", "Active", False),
        ("pending", "Pending", False),
        ("archived", "Archived", False),
        ("rejected", "Rejected", False),
    ],
)
def test_an_approval_says_its_word_and_only_a_switched_off_one_is_a_state(
    status: str, word: str, is_state: bool
) -> None:
    html = _macro("approval_badge(status)", status=status)

    assert re.search(rf">\s*{word}\s*</span>", html)
    assert ("state-paused" in html) is is_state


@pytest.mark.unit
@pytest.mark.parametrize(
    "panel",
    [
        "panels/registration_keys/agent_key_generated_panel.html",
        "settings/registration_keys/registration_key_created_panel.html",
    ],
)
def test_the_button_under_a_new_key_closes_its_panel(panel: str) -> None:
    """`hx-on:click` is the click itself; `hx-on::click` waits for an event of htmx's
    own that never comes."""
    html = templates.get_template(f"partials/{panel}").render(
        agent=SimpleNamespace(id="1", agent_name="edge-1"),
        key=SimpleNamespace(name="Production"),
        plaintext_key="shown-once",
        recoverable=True,
    )

    button = html[html.rindex("<button") :]
    assert "Saved The Key - Close" in button
    assert re.search(r'hx-on:click="[^"]*closeSidePanel[^"]*refreshPage', button)


@pytest.mark.unit
def test_no_approval_draws_no_badge() -> None:
    assert _macro("approval_badge(status)", status=None).strip() == ""


@pytest.mark.unit
@pytest.mark.parametrize(("kind", "role"), [("success", "status"), ("error", "alert")])
def test_a_saved_form_is_told_by_the_mark_the_script_waits_for(
    kind: str, role: str
) -> None:
    html = templates.get_template("partials/agents/status_message.html").render(
        kind=kind, message="<b>said</b>"
    )

    assert f'data-status="{kind}"' in html
    assert f'role="{role}"' in html
    assert "&lt;b&gt;said&lt;/b&gt;" in html
    assert """'[data-status="success"]'""" in (SCRIPTS / "agents.js").read_text()


@pytest.mark.integration
@pytest.mark.parametrize("status", list(BUTTONS))
async def test_the_panel_posts_its_fields_and_offers_what_the_status_allows(
    db: AsyncSession, editor: AsyncClient, status: str
) -> None:
    agent = make_agent(
        approval_status=status, tags=["edge"], status_reason="Moved to a new host"
    )
    db.add(agent)
    await db.flush()

    page = await editor.get(
        f"/agents/{agent.id}/edit-form", headers={"HX-Request": "true"}
    )

    assert page.status_code == 200, page.text[:300]
    form = page.text[page.text.index('id="agent-edit-form"') :]
    assert set(re.findall(r'\bname="([^"]+)"', form)) == POSTED
    offered = re.findall(
        r'hx-on::after-request="[^"]*refreshPage[^"]*">\s*<button(?:(?!</button>).)*?'
        rf'data-ajax-url="[^"]*/agents/{agent.id}/(\w+)-web',
        page.text,
        re.DOTALL,
    )
    assert sorted(offered) == sorted(BUTTONS[status])
    said = "Moved to a new host" in page.text
    assert said is (status in ("paused", "disabled", "rejected"))


@pytest.mark.integration
async def test_an_agent_past_its_figures_is_drawn_in_warning(
    db: AsyncSession, editor: AsyncClient
) -> None:
    """A backlog, a list of tags and no key, each on the card."""
    db.add(
        make_agent(agent_name="edge-9", tags=["edge", "eu"], stored_reports_count=12)
    )
    await db.flush()

    page = (await editor.get("/agents")).text
    card = page[page.index("edge-9") :]

    assert re.search(r'text-warning">12</p>', card)
    assert re.search(r">\s*edge\s*</span>", card)
    assert "Generate Agent Key" in card


@pytest.mark.integration
@pytest.mark.parametrize(
    ("status", "mark", "framed"),
    [
        ("active", "down", True),
        ("paused", "paused", False),
        ("disabled", "paused", False),
    ],
)
async def test_only_an_agent_that_should_run_is_drawn_as_trouble_when_silent(
    db: AsyncSession, editor: AsyncClient, status: str, mark: str, framed: bool
) -> None:
    db.add(
        make_agent(
            agent_name="quiet-1",
            approval_status=status,
            last_seen=utc_now() - timedelta(days=2),
        )
    )
    await db.flush()

    page = (await editor.get("/agents")).text
    card = page[page.index("Active Agents Section") : page.index("quiet-1")]

    assert re.search(rf'text-state-{mark}-text[^>]*aria-label="Status: Silent"', card)
    assert ("border-state-down/40" in card) is framed
