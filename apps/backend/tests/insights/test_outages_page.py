"""The Outages page: what it lists, and its button."""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from app.core import long_reading
from app.core.datetime_utils import utc_now
from app.core.long_reading import Turns
from app.db.database import AsyncSessionLocal
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.schemas.auth_schema import CurrentUserDTO
from app.schemas.insight_schema import WhatHappened
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.notification_log_core_service import (
    NotificationLogCoreService,
)
from app.services.views import outages_view_service
from app.services.views.outages_view_service import OutagesViewService, kept_lists
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.outages import MINUTE, outage
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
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
    read, roles = InsightCoreService._what_happened, []

    async def counted(
        db: AsyncSession, role: UserRole, hours: int, **named: Any
    ) -> WhatHappened:
        roles.append(role)
        return await read(db, role, hours, **named)

    monkeypatch.setattr(InsightCoreService, "_what_happened", counted)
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
    # The color and shape of a state are for what is so now.
    assert ["text-state-down-text" in row for row in rows] == [True, False]
    assert "text-state-" not in rows[1]
    assert "was down" in rows[1] and "4m" in rows[1] and "Nobody was" in rows[1]
    assert "&lt;b&gt;refused" in rows[0] and "<b>refused" not in rows[0]
    assert "1 going on now, 2 in all" in page.text
    assert f'hx-get="{LIST}?hours=24"' in page.text


async def test_it_says_when_it_lists_the_newest_alone(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        assert "are listed" not in (await http.get(LIST)).text
        kept_lists.clear()
        monkeypatch.setattr(outages_view_service, "MAX_OUTAGES", 1)
        cut = (await http.get(LIST)).text
    assert "1 going on now, 2 in all." in cut
    assert "The newest 1 are listed." in cut
    assert "was down" not in cut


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


async def test_nobody_is_on_a_page_drawn_before_the_next_outage(
    db: AsyncSession,
) -> None:
    fleet = await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        pressed = await _press(http)
        (back,) = re.findall(r'hx-delete="([^"]*)"', pressed.text)
        now = utc_now()
        db.add_all(
            make_check_result(
                check_id=fleet["down"].id,
                agent_id=fleet["down"].agent_id,
                timestamp=now - ago * timedelta(seconds=1),
                success=ago == 10,
            )
            for ago in (10, 5)
        )
        await db.flush()
        kept_lists.clear()
        async with web_client_as(db, "editor") as other:
            await _press(other)
        stale = await http.delete(html.unescape(back), headers={"HX-Request": "true"})
    assert stale.status_code == 409
    assert "is over" in stale.headers["HX-Trigger"]
    count = select(func.count()).select_from(OutageAcknowledgement)
    assert (await db.execute(count)).scalar_one() == 2


async def test_only_the_periods_it_offers_are_read(
    db: AsyncSession, reads: list[UserRole]
) -> None:
    """Each period is a list of its own, and reading one is what costs."""
    async with web_client_as(db, "viewer") as http:
        said = [
            (await http.get(path, params={"hours": hours})).status_code
            for path in (PAGE, LIST)
            for hours in (1, 23, 24, 72, 167, 168)
        ]
    assert said == [422, 422, 200, 200, 422, 200] * 2
    assert len(reads) == 3


async def test_one_that_waits_for_another_holds_no_connection(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    drawing, go = asyncio.Event(), asyncio.Event()

    async def slow(*_: Any, **__: Any) -> WhatHappened:
        drawing.set()
        await go.wait()
        raise RuntimeError("enough")

    monkeypatch.setattr(InsightCoreService, "_what_happened", slow)
    viewer = CurrentUserDTO(
        id=uuid4(),
        username="ada",
        role=UserRole.VIEWER,
        is_active=True,
        must_change_password=False,
        created_at=utc_now(),
    )
    sessions = [AsyncSessionLocal() for _ in range(5)]
    asked = []
    try:
        for session in sessions:
            # One after another: they share the test's connection, whose savepoints nest.
            asked.append(
                asyncio.create_task(
                    OutagesViewService.draw_list(
                        session, MagicMock(), viewer, 24, lambda _: ""
                    )
                )
            )
            await asyncio.sleep(0.1)
        assert drawing.is_set()
        assert not any(task.done() for task in asked)
        holding = [session.in_transaction() for session in sessions]
    finally:
        go.set()
        await asyncio.gather(*asked, return_exceptions=True)
        for session in reversed(sessions):
            await session.close()
    assert not any(holding[1:])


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


# ── What was stored is answered as stored ─────────────────────────────────────


async def _acknowledged(db: AsyncSession) -> int:
    count = select(func.count()).select_from(OutageAcknowledgement)
    return (await db.execute(count)).scalar_one()


async def test_a_list_that_is_cut_off_makes_no_stored_one_fail(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A statement of the list ends at its limit, once the name is stored: the page is
    left as it is, and says so."""
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)

        async def cut(session: AsyncSession, *_: Any, **__: Any) -> Any:
            await session.execute(text("SET LOCAL statement_timeout = 1"))
            await session.execute(text("SELECT pg_sleep(1)"))

        with monkeypatch.context() as patch:
            patch.setattr(NotificationLogCoreService, "outage_news", cut)
            pressed = await http.post(path, data=values)
        assert pressed.status_code == 200, pressed.text
        assert pressed.headers["HX-Reswap"] == "none"
        assert "You are on it" in pressed.headers["HX-Trigger"]
        assert "a minute" in pressed.headers["HX-Trigger"]
        assert await _acknowledged(db) == 1
        assert "Nobody is" in (await http.get(LIST)).text


async def test_a_list_that_gets_no_turn_makes_no_stored_one_fail(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As many reports as the server reads at once are being read."""
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
        with monkeypatch.context() as patch:
            patch.setattr(long_reading, "turns", Turns(at_once=0, wait=0.01))
            pressed = await http.post(path, data=values)
        assert pressed.status_code == 200, pressed.text
        assert pressed.headers["HX-Reswap"] == "none"
        assert "You are on it" in pressed.headers["HX-Trigger"]
        assert await _acknowledged(db) == 1


class _Gone(Exception):
    sqlstate = "57P01"


@pytest.mark.parametrize(
    "error",
    [PoolTimeoutError("no connection is free"), DBAPIError("SELECT", None, _Gone())],
    ids=["pool", "connection"],
)
async def test_a_list_the_database_fails_at_makes_no_stored_one_fail(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
        fails = AsyncMock(side_effect=error)
        with monkeypatch.context() as patch:
            patch.setattr(NotificationLogCoreService, "outage_news", fails)
            pressed = await http.post(path, data=values)
        assert pressed.status_code == 200, pressed.text
        assert pressed.headers["HX-Reswap"] == "none"
        assert "You are on it" in pressed.headers["HX-Trigger"]
        assert await _acknowledged(db) == 1
        assert "Nobody is" in (await http.get(LIST)).text


async def test_one_that_could_not_be_stored_is_not_said_to_be(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database fails as the name is committed, before any list is read: the error
    goes on as it is, never as that of a list that was not read."""
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
    fails = AsyncMock(side_effect=DBAPIError("COMMIT", None, _Gone()))
    monkeypatch.setattr(outages_view_service, "end_request_transaction", fails)
    viewer = MagicMock(role=UserRole.VIEWER, username="viewer")
    with pytest.raises(DBAPIError):
        await OutagesViewService.acknowledge(
            db,
            MagicMock(),
            viewer,
            UUID(path.split("/")[2]),
            datetime.fromisoformat(values["started_at"]),
            24,
            str,
        )


async def test_a_stored_one_waits_for_anothers_reading_no_longer_than_it_may(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
        get = kept_lists.get

        async def begun_by_another(key: Any, draw: Any, **named: Any) -> str:
            theirs = asyncio.create_task(get(key, asyncio.Event().wait))
            await asyncio.sleep(0)
            try:
                return await asyncio.wait_for(get(key, draw, **named), 5)
            finally:
                theirs.cancel()

        monkeypatch.setattr(kept_lists, "get", begun_by_another)
        monkeypatch.setattr(outages_view_service, "REQUEST_SECONDS", 1)
        pressed = await http.post(path, data=values)
    assert pressed.status_code == 200, pressed.text
    assert pressed.headers["HX-Reswap"] == "none"
    assert await _acknowledged(db) == 1


async def test_a_stored_one_that_waited_for_a_reading_that_was_cut_off(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reading is of somebody who only opened the page."""
    await _fleet(db)
    async with web_client_as(db, "viewer") as http:
        path, values = _button((await http.get(LIST)).text)
        get = kept_lists.get

        async def cut(session: AsyncSession, *_: Any, **__: Any) -> Any:
            await session.execute(text("SET LOCAL statement_timeout = 1"))
            await session.execute(text("SELECT pg_sleep(1)"))

        async def begun_by_another(key: Any, draw: Any, **named: Any) -> str:
            # Its own error is what everyone who waits for it is given.
            monkeypatch.setattr(kept_lists, "get", get)
            with pytest.raises(TimeoutError) as failed:
                viewer = MagicMock(role=UserRole.VIEWER)
                await OutagesViewService.draw_list(db, MagicMock(), viewer, 24, str)
            raise failed.value

        with monkeypatch.context() as patch:
            patch.setattr(NotificationLogCoreService, "outage_news", cut)
            monkeypatch.setattr(kept_lists, "get", begun_by_another)
            pressed = await http.post(path, data=values)
    assert pressed.status_code == 200, pressed.text
    assert await _acknowledged(db) == 1
