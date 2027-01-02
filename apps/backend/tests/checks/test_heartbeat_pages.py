"""Heartbeats on the web: a form of their own, the address to copy, and nothing of an
agent's check that they have not."""

from __future__ import annotations

import re
from dataclasses import fields
from typing import Any
from uuid import UUID

import pytest
from app.models.check_model import Check
from app.models.enum_model import CheckType
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.web.heartbeat_form import HeartbeatFields, HeartbeatGroupFields
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

FORM = {
    "display_name": "nightly backup",
    "period": "1",
    "period_unit": "days",
    "grace": "90",
    "grace_unit": "minutes",
    "tags": "backup, lab",
    "description": "",
    "enabled": "true",
}


async def _made(db: AsyncSession, **over: Any) -> tuple[UUID, str]:
    check, token = await HeartbeatCoreService.create(
        db,
        HeartbeatCreate(
            **{"display_name": "nightly", "period_seconds": 86_400, **over}
        ),
    )
    return check.id, token


async def test_the_form_makes_one_and_shows_its_address(db: AsyncSession) -> None:
    async with web_client_as(db, "editor") as client:
        form = await client.get("/heartbeats/new")
        made = await client.post("/heartbeats", data=FORM)

    assert (form.status_code, made.status_code) == (200, 200), made.text
    check = await db.scalar(
        select(Check).where(Check.check_type == CheckType.HEARTBEAT)
    )
    assert check is not None
    assert (check.display_name, check.interval_seconds) == ("nightly backup", 86_400)
    assert check.tags == ["backup", "lab"]
    beat = (await HeartbeatCoreService._held_to_write(db, check.id))[1]
    assert beat.grace_seconds == 90 * 60
    assert f"/api/v1/ping/{beat.token}" in made.text
    assert f"/api/v1/ping/{beat.token}/fail" in made.text


@pytest.mark.parametrize(
    "bad",
    [{"period": "40"}, {"period_unit": "years"}],
)
async def test_what_it_cannot_be_is_said(db: AsyncSession, bad: dict[str, str]) -> None:
    async with web_client_as(db, "editor") as client:
        resp = await client.post("/heartbeats", data=FORM | bad)
    assert resp.status_code == 422
    assert await db.scalar(select(Check.id)) is None


@pytest.mark.parametrize(
    ("path", "taken"),
    [
        ("/heartbeats/new", HeartbeatFields),
        ("/heartbeat-groups/new", HeartbeatGroupFields),
    ],
)
async def test_a_form_has_each_field_its_save_takes_and_no_other(
    db: AsyncSession, path: str, taken: type[HeartbeatFields | HeartbeatGroupFields]
) -> None:
    async with web_client_as(db, "editor") as client:
        page = (await client.get(path)).text
    drawn = re.findall(r'<(?:input|select|textarea)\b[^>]*?\sname="(\w+)"', page)
    assert set(drawn) == {field.name for field in fields(taken)}
    # One of each, but for the three ways to say when a job runs.
    assert sorted(drawn) == sorted([*set(drawn), "runs", "runs"])
    assert len(re.findall(r'<input\b[^>]*name="runs"[^>]*\schecked', page)) == 1


async def test_a_saved_form_changes_only_what_was_typed(db: AsyncSession) -> None:
    check_id, token = await _made(db, tags=["a", "b"], description="d")
    async with web_client_as(db, "editor") as client:
        page = await client.get(f"/heartbeats/{check_id}/edit")
        saved = await client.post(
            f"/heartbeats/{check_id}",
            data=FORM | {"period": "12", "period_unit": "hours"},
        )

    assert 'value="a, b"' in page.text
    assert saved.status_code == 200, saved.text
    check = await db.get(Check, check_id, populate_existing=True)
    assert check is not None
    assert (check.interval_seconds, check.tags) == (43_200, ["backup", "lab"])
    assert (await HeartbeatCoreService._held_to_write(db, check_id))[1].token == token


async def test_the_panel_shows_an_editor_the_address_and_a_viewer_none(
    db: AsyncSession,
) -> None:
    check_id, token = await _made(db)
    async with web_client_as(db, "editor") as client:
        editor = await client.get(f"/check/{check_id}")
        new = await client.post(f"/heartbeats/{check_id}/replace-address")
    async with web_client_as(db, "viewer") as client:
        viewer = await client.get(f"/check/{check_id}")
        refused = await client.post(f"/heartbeats/{check_id}/replace-address")

    assert token in editor.text
    assert "clone-form" not in editor.text
    assert "every 24 h, up to 1 h late" in editor.text
    assert (new.status_code, token in new.text) == (200, False)
    # Both can be open: Copy finds what it copies by its id.
    ids = [
        set(re.findall(r'id="([\w-]+)" class="select-all"', p.text))
        for p in (editor, new)
    ]
    assert [len(found) for found in ids] == [4, 4]
    assert not ids[0] & ids[1]
    assert viewer.status_code == 200
    assert "luxswirl_hb_" not in viewer.text
    # A refused htmx request moves the page away, and changes nothing.
    assert (refused.status_code, "HX-Redirect" in refused.headers) == (204, True)
    kept = (await HeartbeatCoreService._held_to_write(db, check_id))[1]
    assert kept.token in new.text


async def test_the_check_form_offers_none(db: AsyncSession) -> None:
    async with web_client_as(db, "editor") as client:
        form = await client.get("/checks/create-form")
    assert form.status_code == 200
    assert 'value="heartbeat"' not in form.text
