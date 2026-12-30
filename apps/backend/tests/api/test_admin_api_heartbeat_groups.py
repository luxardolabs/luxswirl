"""Heartbeat groups over the admin API and MCP: an editor makes and changes them and reads
their key, a viewer reads the rest."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.heartbeat_group_key import new_group_key
from app.models.mcp_tool_call_model import MCPToolCall
from fixtures.envelope import api_body
from fixtures.heartbeat_groups import make_group, the_jobs_machine
from fixtures.heartbeats import ADMIN, DAY, HOUR, bearer
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

GROUPS = f"{ADMIN}/heartbeat-groups"
BODY: dict[str, Any] = {
    "name": "backups",
    "defaults": {"period_seconds": DAY, "tags": ["backup"]},
}


async def test_a_groups_life(db: AsyncSession) -> None:
    editor = await bearer(db, "editor")
    async with the_jobs_machine() as http:
        made = await http.post(GROUPS, json=BODY, headers=editor)
        assert made.status_code == 201, made.text
        group = api_body(made)
        assert (group["max_heartbeats"], group["heartbeat_count"]) == (100, 0)
        assert group["defaults"]["grace_seconds"] == HOUR
        assert "display_name" not in group["defaults"]
        await http.post(f"{group['ping_path']}/web07?create=1")

        one = f"{GROUPS}/{group['id']}"
        changed = await http.patch(
            one,
            json={"defaults": {"period_seconds": HOUR}, "max_heartbeats": 5},
            headers=editor,
        )
        listed = api_body(await http.get(GROUPS, headers=editor))
        replaced = api_body(await http.post(f"{one}/replace-key", headers=editor))
        revoked = api_body(await http.post(f"{one}/revoke-key", headers=editor))
        gone = await http.delete(one, headers=editor)
        after = await http.get(one, headers=editor)

        beat = api_body(changed)["heartbeats"][0]
        stays = await http.get(f"{ADMIN}/heartbeats/{beat['check_id']}", headers=editor)

    assert api_body(changed)["name"] == "backups"
    assert (beat["called_as"], beat["latest_status"]) == ("web07", "up")
    assert (listed["total"], listed["items"][0]["heartbeat_count"]) == (1, 1)
    assert replaced["ping_path"] != group["ping_path"]
    assert (revoked["has_key"], revoked["ping_path"]) == (False, None)
    assert (gone.status_code, after.status_code) == (204, 404)
    # As it was made: the group's new defaults are for the next.
    assert (stays.status_code, api_body(stays)["period_seconds"]) == (200, DAY)


async def test_a_viewer_reads_no_key_and_changes_nothing(db: AsyncSession) -> None:
    group_id, path = await make_group(db, description="see token=s3cr3t-tok")
    viewer = await bearer(db, "viewer")
    one = f"{GROUPS}/{group_id}"
    async with the_jobs_machine() as http:
        await http.post(f"{path}/web07?create=1")
        read = await http.get(one, headers=viewer)
        listed = await http.get(GROUPS, headers=viewer)
        refused = [
            await http.post(GROUPS, json=BODY, headers=viewer),
            await http.patch(one, json={"name": "x"}, headers=viewer),
            await http.post(f"{one}/replace-key", headers=viewer),
            await http.post(f"{one}/revoke-key", headers=viewer),
            await http.delete(one, headers=viewer),
        ]
    assert {r.status_code for r in refused} == {403}
    for answer in (read, listed):
        assert answer.status_code == 200, answer.text
        assert "luxswirl_h" not in answer.text
        assert "s3cr3t-tok" not in answer.text
    assert api_body(read)["has_key"] is True
    assert api_body(read)["heartbeats"][0]["made_from"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "taken"},
        {"max_heartbeats": 0},
        {"max_heartbeats": 1_001},
        {"defaults": {}},
        {"defaults": {"period_seconds": DAY, "display_name": "x"}},
        {"defaults": {"period_seconds": DAY, "tags": ["a,b"]}},
    ],
    ids=str,
)
async def test_what_a_group_cannot_be_is_refused(
    db: AsyncSession, bad: dict[str, Any]
) -> None:
    await make_group(db, "taken")
    editor = await bearer(db, "editor")
    async with the_jobs_machine() as http:
        refused = await http.post(GROUPS, json=BODY | bad, headers=editor)
    assert refused.status_code == (409 if "name" in bad else 422), refused.text


async def test_the_tools_do_what_the_routes_do(db: AsyncSession) -> None:
    _, token = await user_with_token(db, "editor", ["checks:*"])
    async with mcp_http() as wire:
        mcp = McpCaller(wire, token)
        group = await mcp.ok("create_heartbeat_group", **BODY)
        one = {"group_id": group["id"]}
        async with the_jobs_machine() as http:
            await http.post(f"{group['ping_path']}/web07?create=1")
        changed = await mcp.ok("update_heartbeat_group", **one, changes={"name": "b"})
        listed = await mcp.ok("list_heartbeat_groups")
        replaced = await mcp.ok("replace_heartbeat_group_key", **one)
        revoked = await mcp.ok("revoke_heartbeat_group_key", **one)
        read = await mcp.ok("get_heartbeat_group", **one)
        deleted = await mcp.ok("delete_heartbeat_group", **one)
        # A key pasted where an id goes is in no audit row.
        key = new_group_key()
        failed, _ = await mcp.call("get_heartbeat_group", group_id=key)
    assert (changed["name"], listed["total"]) == ("b", 1)
    assert replaced["ping_path"] not in (None, group["ping_path"])
    assert (revoked["has_key"], read["heartbeats"][0]["called_as"]) == (False, "web07")
    assert deleted == {"deleted": group["id"], "heartbeats_kept": 1}
    assert failed
    rows = await db.scalars(select(MCPToolCall.arguments))
    assert key not in str(list(rows))
