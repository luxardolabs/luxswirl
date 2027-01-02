"""What the dashboard's list and its scripts rely on, and what each role is offered.

`status-bulk.js` finds a row's box in its `.check-select` and reads the check's id from it;
`check-detail.js` marks the row that is open. The bulk bar is an editor's.
"""

from __future__ import annotations

import re

import pytest
from app.web.templates import templates
from fixtures.factories import make_agent, make_check
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BULK = [
    ("Enable selected checks", 'data-bulk-action="enable"'),
    ("Disable selected checks", 'data-bulk-action="disable"'),
    ("Modify selected checks", "data-toggle-modify"),
    ("Delete selected checks", 'data-bulk-action="delete"'),
    ("Clear selection", "data-clear-selection"),
    ("Toggle selection mode", 'id="toggle-selection-mode"'),
]


def _buttons(markup: str) -> list[str]:
    return re.findall(r"<button\b[^>]*>", markup, re.DOTALL)


async def _dashboard(db: AsyncSession, role: str) -> tuple[str, str]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="one")
    db.add(check)
    await db.flush()
    async with web_client_as(db, role) as web:
        shown = await web.get("/dashboard")
    assert shown.status_code == 200
    return shown.text, str(check.id)


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_the_bulk_buttons_are_an_editors(db: AsyncSession, role: str) -> None:
    markup, _ = await _dashboard(db, role)
    for title, hook in BULK:
        found = [b for b in _buttons(markup) if f'title="{title}"' in b and hook in b]
        assert len(found) == (role != "viewer"), title


async def test_a_row_opens_by_a_button_and_its_box_names_its_check(
    db: AsyncSession,
) -> None:
    markup, check_id = await _dashboard(db, "editor")
    row = markup.split(f'id="check-{check_id}"')[1]
    assert re.search(r"<h3\b[^>]*>\s*<button\b[^>]*>\s*<span>one</span>", row)
    box = re.search(
        r'class="[^"]*\bcheck-select hidden\b.*?<input\b([^>]*)>', row, re.S
    )
    assert box is not None
    assert f'data-check-id="{check_id}"' in box[1]


def test_the_switch_of_a_check_sends_no_field() -> None:
    """The server turns round what is stored, whatever the page showed."""
    shown = templates.env.get_template("partials/checks/toggle_button.html").render(
        check_id="c", enabled=True, toggle_url="/checks/c/toggle"
    )
    (switch,) = re.findall(r"<input\b[^>]*>", shown)
    assert 'role="switch"' in switch and " checked" in switch
    assert 'hx-post="/checks/c/toggle"' in switch
    assert 'hx-params="none"' in switch
    assert "Disable check" in shown
