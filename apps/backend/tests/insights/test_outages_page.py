"""The Outages page: what it lists, and its button."""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.schemas.insight_schema import WhatHappened
from app.services.core.insight_core_service import InsightCoreService
from app.services.views.outages_view_service import kept_lists
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.outages import MINUTE, outage
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _none_kept() -> Iterator[None]:
    """No list drawn for another test."""
    kept_lists.clear()
    yield
    kept_lists.clear()


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[UserRole]:
    """The role of each reading of the outages, as they come."""
    read, roles = InsightCoreService.what_happened, []

    async def counted(
        db: AsyncSession, role: UserRole, hours: int, **named: Any
    ) -> WhatHappened:
        roles.append(role)
        return await read(db, role, hours, **named)

    monkeypatch.setattr(InsightCoreService, "what_happened", counted)
    return roles


PAGE = "/outages"
LIST = "/outages/partials/list"


async def _fleet(db: AsyncSession) -> dict[str, Check]:
    """`down` fails now, `was down` did an hour ago, `up` never."""
    now = utc_now() - timedelta(seconds=20)
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made = {
        name: make_check(agent_id=agent.id, display_name=name)
        for name in ("down", "was down", "up")
    }
    db.add_all(made.values())
    await db.flush()
    db.add_all(
        [
            *(
                make_check_result(
                    check_id=made["down"].id,
                    agent_id=agent.id,
                    timestamp=now - n * MINUTE,
                    success=n > 2,
                    error=None if n > 2 else "<b>refused</b>",
                )
                for n in range(5)
            ),
            *outage(made["was down"], agent, now - 60 * MINUTE, minutes=4),
            make_check_result(check_id=made["up"].id, agent_id=agent.id, timestamp=now),
        ]
    )
    await db.flush()
    return made


def _button(page: str) -> tuple[str, dict[str, str]]:
    """Where the one "I'm on it" button posts, and what."""
    (form,) = re.findall(r"<form[^>]*/acknowledgement.*?</form>", page, re.DOTALL)
    assert 'aria-label="I&#39;m on it: down"' in form
    (path,) = re.findall(r'hx-post="([^"]*)"', form)
    (started_at,) = re.findall(r'name="started_at" value="([^"]*)"', form)
    return html.unescape(path), {"started_at": html.unescape(started_at)}


async def _press(http: AsyncClient) -> Any:
    path, values = _button((await http.get(LIST)).text)
    return await http.post(path, data=values, headers={"HX-Request": "true"})


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_it_lists_what_was_down(db: AsyncSession, role: str) -> None:
    await _fleet(db)
    async with web_client_as(db, role) as http:
        page = await http.get(PAGE)
    assert page.status_code == 200
    rows = re.findall(r"<tr>.*?</tr>", page.text.split("<tbody>")[1], re.DOTALL)
    assert ["Down now" in row for row in rows] == [True, False]
    assert "was down" in rows[1] and "4m" in rows[1] and "Nobody was" in rows[1]
    assert "&lt;b&gt;refused" in rows[0] and "<b>refused" not in rows[0]
    assert "1 going on now, 2 in all" in page.text
    assert f'hx-get="{LIST}?hours=24"' in page.text


async def test_nothing_was_down(db: AsyncSession) -> None:
    async with web_client_as(db, "viewer") as http:
        page = await http.get(PAGE, params={"hours": 168})
        bad = await http.get(PAGE, params={"hours": 169})
    assert "No check was down in this time." in page.text
    assert bad.status_code == 422


async def test_a_viewer_is_on_it_and_no_longer(db: AsyncSession) -> None:
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        pressed = await _press(http)
        assert pressed.status_code == 200, pressed.text
        assert "You are on it" in pressed.headers["HX-Trigger"]
        given = (await db.execute(select(OutageAcknowledgement))).scalar_one()
        assert given.acknowledged_by in pressed.text
        assert "<form" not in pressed.text
        (back,) = re.findall(r'hx-delete="([^"]*)"', pressed.text)
        taken_back = await http.delete(html.unescape(back))
        assert "Nobody is on it now" in taken_back.headers["HX-Trigger"]
        assert _button(taken_back.text)
    count = select(func.count()).select_from(OutageAcknowledgement)
    assert (await db.execute(count)).scalar_one() == 0


async def test_the_second_one_is_told_who_is(db: AsyncSession) -> None:
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
        await http.post(path, data=values)
    given = (await db.execute(select(OutageAcknowledgement))).scalar_one()
    async with web_client_as(db, "editor") as http:
        second = await http.post(path, data=values)
    assert f"{given.acknowledged_by} is on it already" in second.headers["HX-Trigger"]


async def test_a_page_drawn_before_the_outage_was_over(db: AsyncSession) -> None:
    fleet = await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
        db.add(
            make_check_result(
                check_id=fleet["down"].id, agent_id=fleet["down"].agent_id
            )
        )
        await db.flush()
        pressed = await http.post(path, data=values, headers={"HX-Request": "true"})
    assert pressed.status_code == 409
    assert "is over" in pressed.headers["HX-Trigger"]


async def test_pages_open_at_once_are_answered_by_one_reading(
    db: AsyncSession, reads: list[UserRole]
) -> None:
    await _fleet(db)
    for _ in range(3):
        async with web_client_as(db, "viewer") as http:
            listed = await http.get(LIST)
            page = await http.get(PAGE)
        assert "Down now" in listed.text and listed.text in page.text
    assert reads == [UserRole.VIEWER]


async def test_a_role_is_never_given_what_another_reads(
    db: AsyncSession, reads: list[UserRole]
) -> None:
    """An editor reads the error whole, a viewer with its address hidden."""
    fleet = await _fleet(db)
    newest = make_check_result(
        check_id=fleet["down"].id,
        agent_id=fleet["down"].agent_id,
        success=False,
        error="GET https://host.example/hidden-path said no",
    )
    db.add(newest)
    await db.flush()
    seen = {}
    for role in ("editor", "viewer", "admin", "viewer", "editor"):
        async with web_client_as(db, role) as http:
            seen.setdefault(role, []).append((await http.get(LIST)).text)
    assert all("hidden-path" in text for text in seen["editor"] + seen["admin"])
    assert not any("hidden-path" in text for text in seen["viewer"])
    assert sorted(reads) == ["admin", "editor", "viewer"]


async def test_who_is_on_it_shows_at_once_to_everybody(db: AsyncSession) -> None:
    await _fleet(db)
    async with web_client_as(db, "editor") as editor:
        assert "I'm on it" in html.unescape((await editor.get(LIST)).text)
        async with web_client_as(db, "viewer") as viewer:
            await _press(viewer)
        given = (await db.execute(select(OutageAcknowledgement))).scalar_one()
        assert given.acknowledged_by in (await editor.get(LIST)).text
