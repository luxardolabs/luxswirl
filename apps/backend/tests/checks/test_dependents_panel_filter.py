"""Saving the dependents panel detaches only a dependent it listed ticked: one its
filter hid, or one attached since it opened, stays."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.check_model import Check
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _checks(db: AsyncSession) -> tuple[Check, Check, Check, Check]:
    """A parent, its two dependents, and a check on its own."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    parent = make_check(agent_id=agent.id, display_name="gateway")
    db.add(parent)
    await db.flush()
    nas, web_1 = (
        make_check(agent_id=agent.id, display_name=n, depends_on_check_id=parent.id)
        for n in ("nas", "web-1")
    )
    web_2 = make_check(agent_id=agent.id, display_name="web-2")
    db.add_all([nas, web_1, web_2])
    await db.flush()
    return parent, nas, web_1, web_2


async def _save(
    db: AsyncSession, parent: Check, query: str, ticked: list[Check]
) -> str:
    """Open the panel under `query`, tick exactly `ticked`, and save."""
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{parent.id}/dependents{query}")
        data: dict[str, Any] = {}
        for name, value in forms._posted(page.text):
            if name != "dependent_ids":
                data.setdefault(name, []).append(value)
        data["dependent_ids"] = [str(check.id) for check in ticked]
        answer = await web.post(
            f"/checks/{parent.id}/dependents",
            data=data,
            headers={"HX-Request": "true"},
        )
    assert answer.status_code == 200, answer.text[:300]
    return answer.headers["HX-Trigger"]


async def _dependents(db: AsyncSession, parent: Check, *checks: Check) -> list[str]:
    for check in checks:
        await db.refresh(check)
    return [c.display_name for c in checks if c.depends_on_check_id == parent.id]


async def test_a_dependent_the_filter_hid_stays(db: AsyncSession) -> None:
    parent, nas, web_1, web_2 = await _checks(db)
    said = await _save(db, parent, "?search=web", [web_2])
    assert await _dependents(db, parent, nas, web_1, web_2) == ["nas", "web-2"]
    assert "+1" in said


async def test_unfiltered_every_unticked_dependent_is_detached(
    db: AsyncSession,
) -> None:
    parent, nas, web_1, web_2 = await _checks(db)
    await _save(db, parent, "", [web_1])
    assert await _dependents(db, parent, nas, web_1, web_2) == ["web-1"]


async def test_the_count_is_of_the_checks_listed(db: AsyncSession) -> None:
    parent, *_ = await _checks(db)
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{parent.id}/dependents?search=web-2")
    counted = page.text.split('id="dependents-selected-count">')[1].split("<")[0]
    assert " ".join(counted.split()) == "0 of 1 selected"
    assert "Hidden by the filters, and kept: 2" in page.text


async def test_one_attached_since_the_panel_opened_stays(db: AsyncSession) -> None:
    parent, nas, web_1, web_2 = await _checks(db)
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{parent.id}/dependents")
        fields = forms._posted(page.text)
        web_2.depends_on_check_id = parent.id
        await db.flush()
        data: dict[str, list[str]] = {}
        for name, value in fields:
            data.setdefault(name, []).append(value)
        answer = await web.post(
            f"/checks/{parent.id}/dependents",
            data=data,
            headers={"HX-Request": "true"},
        )
    assert answer.status_code == 200, answer.text[:300]
    assert await _dependents(db, parent, nas, web_1, web_2) == ["nas", "web-1", "web-2"]
