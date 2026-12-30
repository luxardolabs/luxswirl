"""A check opened from a page without the dashboard's split screen slides over it.

The outages, alerting and notification pages ask for a check's detail into the
slide-over's container. The bare detail there cannot be closed, squeezes the page
beside it, and holds controls whose target no such page has.
"""

from __future__ import annotations

import pytest
from fixtures.factories import make_agent, make_check
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("target", ["panel-container", "check-detail-panel"])
async def test_a_checks_detail_slides_over_where_there_is_no_split_screen(
    db: AsyncSession, target: str
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="one")
    db.add(check)
    await db.flush()

    async with web_client_as(db, "editor") as web:
        answer = await web.get(
            f"/check/{check.id}", headers={"HX-Request": "true", "HX-Target": target}
        )

    assert answer.status_code == 200
    markup = answer.text
    slides_over = target == "panel-container"
    assert ('role="dialog"' in markup) is slides_over
    assert ('aria-label="Close panel"' in markup) is slides_over
    # Its range, its toggle and its delete put their answer here, on every page.
    assert markup.count('id="check-detail-panel"') == int(slides_over)
    assert 'data-ajax-target="#check-detail-panel"' in markup
    assert markup.count('id="check-detail-v2-content"') == 1
    # htmx reports an element it is told to include and does not find as an error.
    assert ("#run" in markup) is ('id="run"' in markup)
