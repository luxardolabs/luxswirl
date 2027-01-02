"""What the check panel's own controls send: its switch nothing but its request, its two
selects each other's value, and its delete the word of what it moves."""

from __future__ import annotations

import html
import json
import re
from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def _tag(page: str, element: str, marked: str) -> str:
    """The opening tag of the one `element` that holds `marked`, as it reads."""
    (found,) = [
        tag
        for tag in re.findall(rf"<{element}\b(?:[^>\"]|\"[^\"]*\")*>", page)
        if marked in tag
    ]
    return html.unescape(found)


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_switch_says_what_it_does_and_sends_no_field(
    db: AsyncSession, enabled: bool
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, enabled=enabled)
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as web:
        page = (await web.get(f"/check/{check.id}")).text
    async with web_client_as(db, "viewer") as web:
        read = (await web.get(f"/check/{check.id}")).text

    switch = _tag(page, "input", 'role="switch"')
    assert 'hx-params="none"' in switch
    assert "/toggle" in switch
    assert (" checked" in switch) == enabled
    assert ("Disable check" if enabled else "Enable check") in page
    assert 'role="switch"' not in read
    for offered in ("Clone Check", "data-ajax-url", "Run now"):
        assert offered in page
        assert offered not in read


async def test_a_range_and_a_run_are_asked_for_together(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    scripted = make_check(agent_id=agent.id, check_type="synthetic")
    plain = make_check(agent_id=agent.id, check_type="ping")
    db.add_all([scripted, plain])
    await db.flush()
    db.add(
        make_check_result(
            check_id=scripted.id,
            agent_id=agent.id,
            timestamp=utc_now() - timedelta(minutes=1),
            metrics=json.dumps({"synthetic": {"steps": ["Open the page"]}}),
        )
    )
    await db.flush()
    async with web_client_as(db, "viewer") as web:
        page = (await web.get(f"/check/{scripted.id}")).text
        alone = (await web.get(f"/check/{plain.id}")).text

    hours, run = _tag(page, "select", 'id="hours"'), _tag(page, "select", 'id="run"')
    assert 'hx-include="#run"' in hours
    assert 'hx-include="#hours"' in run and 'name="result_id"' in run
    assert "hx-include" not in _tag(alone, "select", 'id="hours"')


async def test_a_delete_that_moves_checks_says_so_while_it_is_armed(
    db: AsyncSession,
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    above, alone = make_check(agent_id=agent.id), make_check(agent_id=agent.id)
    db.add_all([above, alone])
    await db.flush()
    db.add(make_check(agent_id=agent.id, depends_on_check_id=above.id))
    await db.flush()
    async with web_client_as(db, "editor") as web:
        moves = (await web.get(f"/check/{above.id}")).text
        plain = (await web.get(f"/check/{alone.id}")).text

    # The note shows while its button is armed.
    assert "Click again to delete." in moves
    assert 'data-confirm-timeout="10000"' in _tag(moves, "button", "DELETE")
    assert 'x-show="confirm"' in moves[: moves.index("Click again to delete.")]
    assert "Click again to delete." not in plain
    assert 'data-confirm-timeout="3000"' in _tag(plain, "button", "DELETE")
