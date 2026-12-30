"""The check form says how many of its retries the values entered leave room for, by the
rule the agent starts a retry by."""

from __future__ import annotations

import re

import pytest
from agents.test_agent_edit_form_blanks import HX, editor
from app.shared.check_retry import (
    last_attempt_began_by,
    retries_with_room,
    retry_fits,
)
from fixtures.factories import make_agent, make_check
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["editor"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("interval", "timeout", "retry_interval", "retries", "room"),
    [
        (60, 14, 30, 2, 1),
        # 15 + 30 + 15 is the minute itself, and an attempt cut off ends just after.
        (60, 15, 30, 2, 0),
        (60, 5, 30, 2, 1),
        (120, 5, 30, 2, 2),
        (60, 5, 5, 10, 5),
        (60, 10, 30, 0, 0),
        (10, 30, 5, 3, 0),
    ],
)
def test_the_retries_there_is_room_for(
    interval: int, timeout: int, retry_interval: int, retries: int, room: int
) -> None:
    assert retries_with_room(interval, timeout, retry_interval, retries) == room


@pytest.mark.unit
def test_a_retry_and_when_the_last_one_began() -> None:
    assert retry_fits(45, 30, 15)
    assert not retry_fits(44.9, 30, 15)
    assert last_attempt_began_by(60, 5, 30, 1) == 0
    assert last_attempt_began_by(60, 5, 30, 2) == 35
    # A run ends before the next begins.
    assert last_attempt_began_by(60, 30, 30, 3) == 60


async def _room(client: AsyncClient, **fields: str) -> str:
    answer = await client.get("/checks/retry-room", params=fields, headers=HX)
    assert answer.status_code == 200, answer.text
    return re.sub(r"<[^>]*>|\s+", " ", answer.text).strip()


@pytest.mark.integration
async def test_the_form_says_so_as_its_values_change(editor: AsyncClient) -> None:
    values = {
        "interval": "60",
        "timeout_seconds": "15",
        "retry_attempts": "2",
        "retry_interval_seconds": "30",
    }
    assert "room for none of 2 retries" in await _room(editor, **values)
    assert "room for 1 of 2 retries" in await _room(
        editor, **{**values, "timeout_seconds": "14"}
    )
    assert "room for all 2 retries" in await _room(
        editor, **{**values, "interval": "300"}
    )
    assert "No retry" in await _room(editor, **{**values, "retry_attempts": "0"})
    assert "No retry" in await _room(editor)
    assert "room for" in await _room(editor, retry_attempts="1", interval="ab")


@pytest.mark.integration
async def test_an_edit_form_opens_with_it(
    db: AsyncSession, editor: AsyncClient
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, timeout_seconds=15, retry_attempts=2, check_type="tcp"
    )
    db.add(check)
    await db.flush()
    page = (await editor.get(f"/checks/{check.id}/edit-form", headers=HX)).text
    for field, most in {
        "interval": 86400,
        "timeout_seconds": 300,
        "retry_attempts": 10,
        "retry_interval_seconds": 300,
    }.items():
        (shown,) = re.findall(rf'<input[^>]*name="{field}"[^>]*>', page)
        assert f'max="{most}"' in shown
    assert "There is room for none of 2 retries" in page
    assert 'hx-get="/checks/retry-room"' in page
    created = (await editor.get("/checks/create-form", headers=HX)).text
    assert "There is room for 1 of 2 retries" in created


@pytest.mark.integration
@pytest.mark.parametrize(
    "field", ["interval", "timeout_seconds", "retry_attempts", "retry_interval_seconds"]
)
@pytest.mark.parametrize("value", ["9" * 400, "9" * 5000, "-" + "9" * 400, "1e999"])
async def test_a_number_past_what_the_form_takes_is_read_as_its_most(
    editor: AsyncClient, field: str, value: str
) -> None:
    values = {
        "interval": "60",
        "timeout_seconds": "5",
        "retry_attempts": "2",
        "retry_interval_seconds": "30",
    }
    assert "retr" in (await _room(editor, **{**values, field: value})).lower()
