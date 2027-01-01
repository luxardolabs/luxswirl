"""What a viewer reads of a group's defaults is what they read of a heartbeat."""

from __future__ import annotations

from typing import Any

import pytest
from fixtures.heartbeat_groups import make_group, the_jobs_machine
from fixtures.heartbeats import ADMIN, DAY, bearer, make_heartbeat
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "hunter2-tok"
SETTINGS: dict[str, Any] = {
    "period_seconds": DAY,
    "description": f"log in with password={SECRET}",
    "must_contain": [f"password={SECRET}"],
    "must_not_contain": [f"token={SECRET}"],
}


async def test_a_heartbeat_hides_them_from_a_viewer(db: AsyncSession) -> None:
    check_id, _ = await make_heartbeat(db, **SETTINGS)
    viewer = await bearer(db, "viewer")
    async with the_jobs_machine() as http:
        read = await http.get(f"{ADMIN}/heartbeats/{check_id}", headers=viewer)
    assert read.status_code == 200
    assert SECRET not in read.text


async def test_a_group_hides_them_from_a_viewer_on_the_api(db: AsyncSession) -> None:
    group_id, _ = await make_group(db, defaults=SETTINGS)
    viewer = await bearer(db, "viewer")
    async with the_jobs_machine() as http:
        read = await http.get(f"{ADMIN}/heartbeat-groups/{group_id}", headers=viewer)
        listed = await http.get(f"{ADMIN}/heartbeat-groups", headers=viewer)
    assert read.status_code == listed.status_code == 200
    assert [SECRET in each.text for each in (read, listed)] == [False, False]


async def test_an_editor_reads_a_groups_defaults_whole(db: AsyncSession) -> None:
    group_id, _ = await make_group(db, defaults=SETTINGS)
    editor = await bearer(db, "editor")
    async with the_jobs_machine() as http:
        read = await http.get(f"{ADMIN}/heartbeat-groups/{group_id}", headers=editor)
    assert read.text.count(SECRET) == 3


async def test_a_group_hides_them_from_a_viewer_on_the_web(db: AsyncSession) -> None:
    group_id, _ = await make_group(db, defaults=SETTINGS)
    async with web_client_as(db, "viewer") as client:
        panel = await client.get(f"/heartbeat-groups/{group_id}")
    assert panel.status_code == 200
    assert SECRET not in panel.text


async def test_a_group_hides_them_from_a_viewer_over_mcp(db: AsyncSession) -> None:
    group_id, _ = await make_group(db, defaults=SETTINGS)
    _, token = await user_with_token(db, "viewer", ["checks:read"])
    async with mcp_http() as wire:
        group = await McpCaller(wire, token).ok(
            "get_heartbeat_group", group_id=str(group_id)
        )
    assert SECRET not in str(group)
