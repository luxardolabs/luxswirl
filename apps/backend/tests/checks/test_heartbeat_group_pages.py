"""Heartbeat groups on the web: the page, one group's panel, its form and its key."""

from __future__ import annotations

import re

import pytest
from app.models.heartbeat_group_model import HeartbeatGroup
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from fixtures.heartbeat_groups import (
    EDITOR,
    make_group,
    read_group,
    the_jobs_machine,
)
from fixtures.heartbeats import DAY, HOUR
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

FORM = {
    "name": "nightly backups",
    "description": "",
    "max_heartbeats": "40",
    "period": "1",
    "period_unit": "days",
    "grace": "90",
    "grace_unit": "minutes",
    "tags": "backup, lab",
}


async def test_the_form_makes_one_and_shows_what_every_host_runs(
    db: AsyncSession,
) -> None:
    async with web_client_as(db, "editor") as client:
        form = await client.get("/heartbeat-groups/new")
        made = await client.post("/heartbeat-groups", data=FORM)

    assert (form.status_code, made.status_code) == (200, 200), made.text
    group = await db.scalar(select(HeartbeatGroup))
    assert group is not None
    assert (group.name, group.max_heartbeats) == ("nightly backups", 40)
    assert group.defaults["grace_seconds"] == 90 * 60
    assert group.defaults["tags"] == ["backup", "lab"]
    assert f"/api/v1/ping/{group.key}/$(hostname)?create=1" in made.text
    # The status is kept before the hostname is asked for, which sets another.
    assert re.search(r"ended=\$\?; curl .*\$\(hostname\)/\$ended\?create=1", made.text)


@pytest.mark.parametrize(
    "bad",
    [
        {"max_heartbeats": "1001"},
        {"grace_unit": "years"},
        {"period": "40"},
        {"period": ""},
    ],
)
async def test_what_it_cannot_be_is_said(db: AsyncSession, bad: dict[str, str]) -> None:
    async with web_client_as(db, "editor") as client:
        refused = await client.post("/heartbeat-groups", data=FORM | bad)
    assert refused.status_code == 422
    assert await db.scalar(select(HeartbeatGroup.id)) is None


async def test_a_group_is_changed_revoked_and_deleted(db: AsyncSession) -> None:
    group_id, path = await make_group(db, defaults={"period_seconds": DAY})
    async with the_jobs_machine() as http:
        await http.post(f"{path}/web07?create=1")
    one = f"/heartbeat-groups/{group_id}"
    async with web_client_as(db, "editor") as client:
        page = await client.get("/heartbeat-groups")
        panel = await client.get(one)
        form = await client.get(f"{one}/edit")
        saved = await client.post(
            one, data=FORM | {"period": "1", "period_unit": "hours"}
        )
        changed = await read_group(db, group_id)
        check = await client.get(f"/check/{changed.heartbeats[0].check_id}")
        new = await client.post(f"{one}/replace-key")
        revoked = await client.post(f"{one}/revoke-key")
        gone = await client.delete(one)

    assert "1 of 100" in page.text
    assert path in panel.text
    assert "1 heartbeat will go down" in panel.text
    assert "1 heartbeat will stay" in panel.text
    assert 'value="backups"' in form.text
    assert saved.status_code == 200, saved.text
    assert (changed.name, changed.defaults.period_seconds) == ("nightly backups", HOUR)
    assert "In the group nightly backups" in check.text
    assert "luxswirl_hg_" in new.text
    assert path not in new.text
    assert "The key was revoked on" in revoked.text
    assert "luxswirl_hg_" not in revoked.text
    assert "1 heartbeat stayed" in gone.headers["HX-Trigger"]
    assert await db.scalar(select(HeartbeatGroup.id)) is None


async def test_a_viewer_reads_the_heartbeats_and_no_key(db: AsyncSession) -> None:
    group_id, path = await make_group(db)
    async with the_jobs_machine() as http:
        await http.post(f"{path}/web07?create=1")
    async with web_client_as(db, "viewer") as client:
        page = await client.get("/heartbeat-groups")
        panel = await client.get(f"/heartbeat-groups/{group_id}")
        refused = await client.post(f"/heartbeat-groups/{group_id}/revoke-key")

    assert "New Group" not in page.text
    assert "web07" in panel.text
    assert re.search(
        r"text-state-up-text[^<]*<[^§]*?</svg></span>Up</span>", panel.text
    )
    for text in (page.text, panel.text):
        assert "luxswirl_h" not in text
    for control in ("Revoke", "Delete group", "New key"):
        assert control not in panel.text
    assert (refused.status_code, "HX-Redirect" in refused.headers) == (204, True)
    assert (await read_group(db, group_id)).has_key


async def test_the_page_tells_a_full_group_from_one_whose_key_is_revoked(
    db: AsyncSession,
) -> None:
    group_id, path = await make_group(
        db,
        max_heartbeats=1,
        description="Every night",
        defaults={"period_seconds": DAY, "tags": ["rack-7"]},
    )
    async with the_jobs_machine() as http:
        await http.post(f"{path}/web07?create=1")
    (beat,) = (await read_group(db, group_id)).heartbeats
    await HeartbeatCoreService.update(
        db, beat.check_id, HeartbeatUpdate(display_name="Backup of web07")
    )
    revoked, _ = await make_group(db, "zz revoked")
    await HeartbeatGroupCoreService.revoke_key(db, EDITOR, revoked)

    async with web_client_as(db, "viewer") as client:
        page = (await client.get("/heartbeat-groups")).text
        panel = (await client.get(f"/heartbeat-groups/{group_id}")).text

    for part in ("Every night", "Full", "rack-7", "Revoked"):
        assert part in page
    assert "Full: no more are made" in panel
    assert "Shown as Backup of web07" in panel


async def test_many_groups_are_read_page_by_page(db: AsyncSession) -> None:
    for n in range(11):
        await make_group(db, f"group {n:02}")
    async with web_client_as(db, "viewer") as client:
        first = (await client.get("/heartbeat-groups?per_page=10")).text
        second = (await client.get("/heartbeat-groups?per_page=10&page=2")).text
    assert "/heartbeat-groups?page=2&amp;per_page=10" in first
    assert "/heartbeat-groups?page=1&amp;per_page=10" in second
    assert ("group 10" in first, "group 10" in second) == (False, True)
