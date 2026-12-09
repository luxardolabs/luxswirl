"""The synthetic placement judgement through its entry points (the admin API
and MCP over HTTP, the web form's view service), with an admin's write held
open mid-request while a non-admin's write runs, and the documented claims:
a bulk delete judges again on its held rows, an approval waits for the
agent's row within the request wait, an edit sending stale tags never writes
them back, and an editor's pause stays with editors, keeping a distribute
synthetic check within its pool.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.core.exceptions import AuthorizationException
from app.core.rate_limit import limiter
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.main import app as main_app
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.models.check_model import Check
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.views.agents_view_service import AgentsViewService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy import select, update
from starlette.routing import Mount, Route

pytestmark = pytest.mark.integration

AGENTS = "/api/v1/admin/agents"
CHECKS = "/api/v1/admin/checks"
TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)
TAG = "role:browser"
FULL = ["*"]
READ_WRITE = ["*:read", "*:write"]


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=main_app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        timeout=30,
    ) as c:
        yield c
    limiter.reset()


async def _token(worker_db, role: str, scopes: list[str]) -> dict[str, str]:
    async with worker_db() as s:
        user = make_user(role=role)
        s.add(user)
        await s.flush()
        _, plaintext = await ApiTokenCoreService.create_token(
            s, user.id, ApiTokenCreate(name=role, scopes=scopes)
        )
        await s.commit()
    return {"Authorization": f"Bearer {plaintext}"}


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _synthetic(worker_db, owner: UUID, mode: str, selector: dict) -> UUID:
    async with worker_db() as s:
        check = make_check(
            agent_id=owner,
            check_type="synthetic",
            target=TARGET,
            script_code=SCRIPT,
            assignment_mode=mode,
            agent_selector=selector,
        )
        s.add(check)
        await s.commit()
        return check.id


async def _tags(worker_db, agent_id: UUID) -> list[str] | None:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return agent.tags


async def _reaching(worker_db, agent_id: UUID) -> set[UUID]:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return await AgentAssignmentCoreService.synthetic_checks_reaching(s, agent)


async def _runs(worker_db, agent_id: UUID) -> set[UUID]:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return {
            c.id
            for c in await AgentAssignmentCoreService.get_checks_for_agent(s, agent)
        }


def _hold_admin_create(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause the first check create (after its locks, before its commit)."""
    started, release = asyncio.Event(), asyncio.Event()
    original = AlertCoreService.assign_global_alerts_to_check

    async def held(db, check_id):
        if not started.is_set():
            started.set()
            await release.wait()
        return await original(db, check_id)

    monkeypatch.setattr(
        AlertCoreService, "assign_global_alerts_to_check", staticmethod(held)
    )
    return started, release


def _replicated_body(owner: UUID) -> dict[str, Any]:
    return {
        "agent_id": str(owner),
        "display_name": "browse",
        "check_type": "synthetic",
        "target": TARGET,
        "script_code": SCRIPT,
        "assignment_mode": "replicate",
        "agent_selector": {"tags": [TAG]},
    }


# ── Admin API: retag / approve against an admin's create held open ───────────


async def test_an_editors_retag_over_http_waits_for_an_admins_create(
    worker_db, client, monkeypatch
) -> None:
    owner = await _agent(worker_db, tags=["role:other"])
    target = await _agent(worker_db, tags=["zone:a"])
    admin = await _token(worker_db, "admin", FULL)
    editor = await _token(worker_db, "editor", FULL)
    started, release = _hold_admin_create(monkeypatch)

    admin_req = asyncio.create_task(
        client.post(CHECKS, json=_replicated_body(owner), headers=admin)
    )
    await asyncio.wait_for(started.wait(), 10)
    editor_req = asyncio.create_task(
        client.patch(f"{AGENTS}/{target}", json={"tags": [TAG]}, headers=editor)
    )
    await asyncio.sleep(1)
    release.set()
    admin_resp, editor_resp = await admin_req, await editor_req

    assert admin_resp.status_code == 201, admin_resp.text
    assert editor_resp.status_code in (403, 409), editor_resp.text
    assert await _tags(worker_db, target) == ["zone:a"]
    assert await _reaching(worker_db, target) == set()


async def test_an_editors_retag_with_no_synthetic_selected_is_made(
    worker_db, client
) -> None:
    target = await _agent(worker_db, tags=["zone:a"])
    editor = await _token(worker_db, "editor", FULL)
    resp = await client.patch(
        f"{AGENTS}/{target}", json={"tags": [TAG]}, headers=editor
    )
    assert resp.status_code == 200, resp.text
    assert await _tags(worker_db, target) == [TAG]


@pytest.mark.parametrize(("scopes", "allowed"), [(READ_WRITE, False), (FULL, True)])
async def test_an_admin_token_without_checks_admin_cannot_retag_into_a_selector(
    worker_db, client, scopes, allowed
) -> None:
    owner = await _agent(worker_db, tags=["role:other"])
    target = await _agent(worker_db, tags=["zone:a"])
    await _synthetic(worker_db, owner, "replicate", {"tags": [TAG]})
    token = await _token(worker_db, "admin", scopes)
    resp = await client.patch(f"{AGENTS}/{target}", json={"tags": [TAG]}, headers=token)
    assert (resp.status_code == 200) is allowed, resp.text
    assert (await _tags(worker_db, target) == [TAG]) is allowed


async def test_an_editors_approval_over_http_waits_for_an_admins_create(
    worker_db, client, monkeypatch
) -> None:
    owner = await _agent(worker_db, tags=["role:other"])
    pending = await _agent(worker_db, approval_status="pending", tags=[TAG])
    admin = await _token(worker_db, "admin", FULL)
    editor = await _token(worker_db, "editor", FULL)
    started, release = _hold_admin_create(monkeypatch)

    admin_req = asyncio.create_task(
        client.post(CHECKS, json=_replicated_body(owner), headers=admin)
    )
    await asyncio.wait_for(started.wait(), 10)
    editor_req = asyncio.create_task(
        client.post(f"{AGENTS}/{pending}/approve", headers=editor)
    )
    await asyncio.sleep(1)
    release.set()
    admin_resp, editor_resp = await admin_req, await editor_req

    assert admin_resp.status_code == 201, admin_resp.text
    assert editor_resp.status_code in (403, 409), editor_resp.text
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, pending)
        assert agent.approval_status == "pending"


async def test_a_web_form_edit_waits_for_an_admins_create(
    worker_db, client, monkeypatch
) -> None:
    """The web edit form's seam (the view service the PATCH route calls), for
    an editor: tags sent as stored go through; tags into the selector the
    admin's create commits are refused."""
    owner = await _agent(worker_db, tags=["role:other"])
    target = await _agent(worker_db, tags=["zone:a"])
    admin = await _token(worker_db, "admin", FULL)
    editor_user = make_user(role="editor")
    started, release = _hold_admin_create(monkeypatch)

    async def form(tags: str) -> Any:
        async with worker_db() as s:
            try:
                out = await AgentsViewService.handle_update_agent_form(
                    s, target, {"tags": tags, "hostname": "h"}, editor_user
                )
            except AuthorizationException:
                await s.rollback()
                return "refused"
            await s.commit()
            return out

    admin_req = asyncio.create_task(
        client.post(CHECKS, json=_replicated_body(owner), headers=admin)
    )
    await asyncio.wait_for(started.wait(), 10)
    as_stored = asyncio.create_task(form("zone:a"))
    retag = asyncio.create_task(form(f"zone:a, {TAG}"))
    await asyncio.sleep(1)
    release.set()
    assert (await admin_req).status_code == 201
    assert (await as_stored)[0] == "success"
    assert await retag == "refused"
    assert await _tags(worker_db, target) == ["zone:a"]
    assert await _reaching(worker_db, target) == set()


# ── MCP: update_check / clone_check of a replicate synthetic check ───────────


def _mcp_app(monkeypatch) -> StreamableHTTPSessionManager:
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    patched = MCPAuthMiddleware(StreamableHTTPASGIApp(manager))
    for route in main_app.router.routes:
        if (isinstance(route, Mount) and route.path == "/mcp") or (
            isinstance(route, Route) and route.path == "/mcp"
        ):
            monkeypatch.setattr(route, "app", patched)
    return manager


async def _mcp_call(client, token: dict[str, str], name: str, args: dict) -> dict:
    resp = await client.post(
        "/mcp/",
        headers={
            **token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize(("scopes", "allowed"), [(READ_WRITE, False), (FULL, True)])
async def test_mcp_update_and_clone_of_a_replicate_synthetic(
    worker_db, monkeypatch, scopes, allowed
) -> None:
    owner = await _agent(worker_db, tags=["role:other"])
    other = await _agent(worker_db, tags=["role:new"])
    check_id = await _synthetic(worker_db, owner, "replicate", {"tags": [TAG]})
    token = await _token(worker_db, "admin", scopes)
    manager = _mcp_app(monkeypatch)
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=main_app),
            base_url=f"https://{settings.allowed_hosts[0]}",
            timeout=30,
        ) as c,
    ):
        updated = await _mcp_call(
            c,
            token,
            "update_check",
            {
                "check_id": str(check_id),
                "changes": {
                    "assignment_mode": "replicate",
                    "agent_selector": {"tags": ["role:new"]},
                },
            },
        )
        cloned = await _mcp_call(
            c,
            token,
            "clone_check",
            {"check_id": str(check_id), "changes": {"display_name": "browse-2"}},
        )
    async with worker_db() as s:
        stored = await s.get(Check, check_id)
        clones = (
            await s.scalars(select(Check).where(Check.display_name == "browse-2"))
        ).all()
    moved = stored.agent_selector == {"tags": ["role:new"]}
    assert moved is allowed, json.dumps(updated)[:500]
    assert (len(clones) == 1) is allowed, json.dumps(cloned)[:500]
    assert (await _reaching(worker_db, other) != set()) is allowed


# ── An editor's agent status change within a pool ──────────────────────────


async def test_an_editors_pause_keeps_a_distribute_synthetic_check_in_its_pool(
    worker_db, client
) -> None:
    """A distribute synthetic check runs on one agent of its pool. An editor's
    pause of that agent stays with editors (the owner's ruling): it is made,
    and the check moves to another agent of the pool its selector names, never
    to an agent outside it. A retag of the same agent out of the selector is
    still refused to an editor."""
    owner = await _agent(worker_db, tags=["role:other"])
    a = await _agent(worker_db, tags=["pool:x"])
    b = await _agent(worker_db, tags=["pool:x"])
    outsider = await _agent(worker_db, tags=["pool:y"])
    check_id = await _synthetic(worker_db, owner, "distribute", {"tags": ["pool:x"]})
    runs_a, runs_b = await _runs(worker_db, a), await _runs(worker_db, b)
    first, second = (a, b) if check_id in runs_a else (b, a)
    assert check_id in (runs_a | runs_b)
    assert check_id not in await _runs(worker_db, second)

    editor = await _token(worker_db, "editor", FULL)
    retag = await client.patch(
        f"{AGENTS}/{first}", json={"tags": ["pool:y"]}, headers=editor
    )
    assert retag.status_code == 403, retag.text

    pause = await client.post(
        f"{AGENTS}/{first}/pause", json={"reason": "x"}, headers=editor
    )
    assert pause.status_code == 200, pause.text
    assert check_id in await _runs(worker_db, second)
    assert check_id not in await _runs(worker_db, outsider)


# ── Doc claims ──────────────────────────────────────────────────────────────


async def test_an_admins_bulk_delete_leaves_a_check_that_became_placed_alone(
    worker_db, monkeypatch
) -> None:
    """A check retyped to a replicate synthetic between the bulk delete's
    first read and its row locks is found again on the held rows, with the
    placement lock not held, and left alone rather than deleted."""
    owner = await _agent(worker_db)
    async with worker_db() as s:
        check = make_check(agent_id=owner)
        s.add(check)
        await s.commit()
        check_id = check.id

    original = CheckCRUD.any_placed_by_selector
    raced = {"done": False}

    async def read_then_retype(db, **kw):
        found = await original(db, **kw)
        if not raced["done"]:
            raced["done"] = True
            async with worker_db() as other:
                await other.execute(
                    update(Check)
                    .where(Check.id == check_id)
                    .values(
                        check_type="synthetic",
                        target=TARGET,
                        script_code=SCRIPT,
                        assignment_mode="replicate",
                        agent_selector={"tags": [TAG]},
                    )
                )
                await other.commit()
        return found

    monkeypatch.setattr(
        CheckCRUD, "any_placed_by_selector", staticmethod(read_then_retype)
    )
    seen: dict[str, bool] = {}
    original_delete = CheckCRUD.bulk_delete_by_ids

    async def spy(db, ids):
        seen["held"] = await CheckCRUD.holds_placement(db)
        return await original_delete(db, ids)

    monkeypatch.setattr(CheckCRUD, "bulk_delete_by_ids", staticmethod(spy))
    async with worker_db() as s:
        outcome = await CheckCoreService.bulk_delete(s, [check_id], actor_is_admin=True)
        await s.commit()
    assert raced["done"]
    assert seen.get("held", True) or outcome["success_count"] == 0, (
        f"deleted a synthetic replicate check without the placement lock: {outcome}"
    )


async def test_an_editors_approval_waits_for_the_agent_row_within_the_request_wait(
    worker_db, client
) -> None:
    """A non-admin's approval holds the agent's row within the request wait
    (60% of the 5 s statement timeout): a hold of the pending agent's row for
    4.2 s answers it busy by about 3 s, so the placement lock it holds is
    never held longer."""
    pending = await _agent(worker_db, approval_status="pending", tags=["zone:a"])
    editor = await _token(worker_db, "editor", FULL)

    async def approve() -> tuple[httpx.Response, float]:
        started = time.monotonic()
        resp = await client.post(f"{AGENTS}/{pending}/approve", headers=editor)
        return resp, time.monotonic() - started

    async with worker_db() as holder:
        await AgentCRUD.lock_without_key(holder, pending)
        req = asyncio.create_task(approve())
        await asyncio.sleep(4.2)
        await holder.commit()
    resp, elapsed = await req
    assert elapsed < 3.8 and resp.status_code == 409, (resp.status_code, elapsed)


async def test_an_editors_edit_sending_stale_tags_never_reverts_an_admins_retag(
    worker_db, client, monkeypatch
) -> None:
    """An admin's retag (into a synthetic check's selector) is flushed but not
    committed when an editor's PATCH sends the tags it read (the old ones, as
    the web form does): the editor's write is not judged, and must not write
    the old tags back over the admin's (which would move the check)."""
    owner = await _agent(worker_db, tags=["role:other"])
    target = await _agent(worker_db, tags=["zone:a"])
    check_id = await _synthetic(worker_db, owner, "replicate", {"tags": [TAG]})
    admin = await _token(worker_db, "admin", FULL)
    editor = await _token(worker_db, "editor", FULL)
    started, release = asyncio.Event(), asyncio.Event()
    original = AgentCRUD.save_and_reload_agent

    async def held(db, agent):
        if not started.is_set():
            await db.flush()
            started.set()
            await release.wait()
        return await original(db, agent)

    monkeypatch.setattr(AgentCRUD, "save_and_reload_agent", staticmethod(held))
    admin_req = asyncio.create_task(
        client.patch(f"{AGENTS}/{target}", json={"tags": [TAG]}, headers=admin)
    )
    await asyncio.wait_for(started.wait(), 10)
    editor_req = asyncio.create_task(
        client.patch(
            f"{AGENTS}/{target}",
            json={"tags": ["zone:a"], "log_level": "DEBUG"},
            headers=editor,
        )
    )
    await asyncio.sleep(1)
    release.set()
    assert (await admin_req).status_code == 200
    editor_resp = await editor_req
    assert editor_resp.status_code in (200, 403, 409), editor_resp.text
    assert await _tags(worker_db, target) == [TAG]
    assert await _reaching(worker_db, target) == {check_id}
