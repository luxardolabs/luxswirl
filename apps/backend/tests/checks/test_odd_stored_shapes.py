"""A check that stores its assertions in any other shape than a list is changed,
mended, imported over, cloned, retyped and placed as any check is, and shows a viewer no
credential; and the audit of a call keeps what it asserts."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.models.agent_model import Agent
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import FEATURE_ACCEPTED_STATUSES
from checks import test_accepted_statuses as base
from fixtures.factories import make_check
from httpx import AsyncClient
from mcp_server.test_mcp_wire import _call, _headers, _payload, _token, wire_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new, old = base.api, base.new, base.old
ENTRY = {"on": "body", "op": "contains", "value": "Welcome"}


async def _odd(db: AsyncSession, agent: Agent, stored: object) -> Any:
    check = make_check(
        agent_id=agent.id,
        display_name="odd",
        check_type="http",
        target=base.URL,
        check_config={"assertions": stored},
    )
    db.add(check)
    await db.flush()
    return check


ODD = pytest.mark.parametrize(
    "stored",
    [[ENTRY], ENTRY, "Welcome", 3, True],
    ids=["control", "dict", "text", "int", "bool"],
)


@ODD
async def test_a_change_of_a_check_storing_no_list_is_answered(
    db: AsyncSession, api: AsyncClient, new: Agent, stored: object
) -> None:
    check = await _odd(db, new, stored)
    changed = await api.patch(f"{base.CHECKS}/{check.id}", json={"http_method": "POST"})
    assert changed.status_code in (200, 422), changed.text


@ODD
async def test_a_check_storing_no_list_can_be_mended(
    db: AsyncSession, api: AsyncClient, new: Agent, stored: object
) -> None:
    check = await _odd(db, new, stored)
    changed = await api.patch(f"{base.CHECKS}/{check.id}", json={"assertions": [ENTRY]})
    assert changed.status_code == 200, changed.text


@ODD
@pytest.mark.parametrize("named", [{}, {"assertions": None}, {"http_method": "POST"}])
async def test_an_import_replaces_an_odd_row(
    db: AsyncSession, new: Agent, stored: object, named: dict[str, Any]
) -> None:
    check = await _odd(db, new, stored)
    done = await CheckTransferCoreService.bulk_import_checks(
        db,
        new.id,
        [{"name": "odd", "check_type": "http", "target": base.URL, **named}],
        overwrite=True,
        actor_is_admin=True,
    )
    await db.refresh(check)
    for error in done["errors"]:
        assert "assertion" in error["error"].lower(), error
    if named == {"assertions": None}:
        assert not done["errors"]
        assert not check.assertions


SECRET = "https://u:hunter2@site.test/?token=abc123"


@pytest.mark.parametrize(
    "stored",
    [
        [{**ENTRY, "value": SECRET}],
        [{**ENTRY, "value": {"a": SECRET}}],
        [{**ENTRY, "value": [SECRET]}],
        [{**ENTRY, SECRET: "x"}],
    ],
    ids=["control", "nested_dict", "nested_list", "key"],
)
async def test_a_viewer_reads_no_credential_of_an_odd_list(
    db: AsyncSession, new: Agent, stored: object
) -> None:
    check = await _odd(db, new, stored)
    token = await _token(db, "viewer", ["*"])
    async with wire_client() as client:
        read = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("get_check", {"check_id": str(check.id)}),
        )
    assert _payload(read)["assertions"]
    assert "hunter2" not in read.text


async def test_what_the_audit_keeps(db: AsyncSession, new: Agent) -> None:
    token = await _token(db, "editor", ["*"])
    async with wire_client() as client:
        made = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "create_check",
                {
                    "agent_id": str(new.id),
                    "display_name": "c",
                    "check_type": "http",
                    "target": base.URL,
                    "accepted_statuses": ["200", "401"],
                    "assertions": [ENTRY, {**ENTRY, "value": SECRET}],
                },
            ),
        )
        assert _payload(made)["id"]
        await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "update_check",
                {"check_id": _payload(made)["id"], "changes": {"assertions": [ENTRY]}},
            ),
        )
    rows = (await db.execute(select(MCPToolCall))).scalars().all()
    kept = [getattr(r, "arguments", None) for r in rows]
    assert "hunter2" not in json.dumps(kept, default=str)
    created = next(k for k in kept if k and "assertions" in k)
    assert created["accepted_statuses"] == ["200", "401"]
    assert created["assertions"][0] == ENTRY


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
@pytest.mark.parametrize("stored", [[ENTRY], "Welcome", None])
async def test_who_runs_a_placed_check_is_one_answer(
    db: AsyncSession, new: Agent, old: Agent, mode: str, stored: object
) -> None:
    mid = await base._agent(db, "mid", new=False)
    mid.features = [FEATURE_ACCEPTED_STATUSES]
    agents = [new, old, mid]
    for agent in agents:
        agent.tags = ["edge"]
    check = make_check(
        agent_id=old.id,
        display_name="placed",
        check_type="json",
        target=base.URL,
        check_config={"accepted_statuses": ["200", "401"], "assertions": stored},
        assignment_mode=mode,
        agent_selector={"tags": ["edge"]},
    )
    db.add(check)
    await db.flush()
    placed = set((await AgentAssignmentCoreService.placement(db))[check.id])
    running = set(await AgentAssignmentCoreService.agents_running(db, check))
    served = set()
    for agent in agents:
        got = await CheckApiCoreService.check_list_for_agent(
            db,
            agent.id,
            verified_key_hash=agent.api_key_hash,
            features=agent.features or (),
        )
        if check.id in {c.id for c in got.checks}:
            served.add(agent.id)
    assert placed == running == served
    able = {new.id} if stored else {new.id, mid.id}
    assert placed <= able


@ODD
async def test_a_clone_of_an_odd_check_is_answered(
    db: AsyncSession, api: AsyncClient, new: Agent, stored: object
) -> None:
    check = await _odd(db, new, stored)
    made = await api.post(
        f"{base.CHECKS}/{check.id}/clone", json={"display_name": "copy"}
    )
    assert made.status_code in (201, 422), made.text


@ODD
async def test_a_retype_of_an_odd_check_is_answered(
    db: AsyncSession, api: AsyncClient, new: Agent, stored: object
) -> None:
    check = await _odd(db, new, stored)
    made = await api.patch(
        f"{base.CHECKS}/{check.id}",
        json={"check_type": "json", "json_path": "a", "expected_value": "1"},
    )
    assert made.status_code == 200, made.text
    await db.refresh(check)
    assert check.assertions is None
