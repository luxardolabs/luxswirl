"""The placement judgement against races through the real HTTP clients, with
real commits: a pending agent's heartbeat retag racing an editor's approval
never leaves the agent active under a synthetic check's selector; an editor's
bulk delete job spares a check an admin retyped to a replicate synthetic
meanwhile; and an admin's single disable of a check placed by selector waits
for the placement lock.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.check_crud import CheckCRUD
from app.main import app as main_app
from app.models.check_model import Check
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import CheckUpdate
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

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


@pytest_asyncio.fixture
async def client(monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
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


async def _reaching(worker_db, agent_id: UUID) -> set[UUID]:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return await AgentAssignmentCoreService.synthetic_checks_reaching(s, agent)


# ── A pending agent's heartbeat retag racing an editor's approval ──────────


async def test_a_pending_heartbeat_retag_racing_an_editors_approval_never_places(
    worker_db, client
) -> None:
    """A pending agent (anyone holding the registration key) suggests tags by
    heartbeat. It fires a heartbeat with a replicate synthetic check's tag at
    the same moment an editor approves it (judged on the tags it had). The
    editor's approval must never leave the agent active with the selector's
    tag: either the approval sees the new tags and is refused, or the
    heartbeat lands after approval and is not applied."""
    owner = await _agent(worker_db, tags=["role:other"])
    check_id = await _synthetic(worker_db, owner, "replicate", {"tags": [TAG]})
    editor = await _token(worker_db, "editor", FULL)
    async with worker_db() as s:
        _, reg_key = await RegistrationKeyCoreService.create_key(
            s, RegistrationKeyCreate(name="race"), created_by="tests"
        )
        await s.commit()

    for round_ in range(8):
        limiter.reset()
        resp = await client.post(
            "/api/v1/agent/register",
            json={"hostname": f"edge-{round_}", "tags": ["zone:a"]},
            headers={"Authorization": f"Bearer {reg_key}"},
        )
        assert resp.status_code == 201, resp.text
        agent_id = UUID(api_body(resp)["agent_id"])
        secret = api_body(resp)["recovery_secret"]

        async def heartbeat(agent_id: UUID = agent_id, secret: str = secret) -> int:
            r = await client.post(
                "/api/v1/agent/heartbeat",
                json={
                    "agent_id": str(agent_id),
                    "timestamp": utc_now().isoformat(),
                    "status": "online",
                    "tags": [TAG],
                },
                headers={
                    "Authorization": f"Bearer {reg_key}",
                    "X-Agent-Recovery-Secret": secret,
                },
            )
            return r.status_code

        approve = client.post(f"{AGENTS}/{agent_id}/approve", headers=editor)
        if round_ % 2:
            approve_resp, _ = await asyncio.gather(approve, heartbeat())
        else:
            _, approve_resp = await asyncio.gather(heartbeat(), approve)
        assert approve_resp.status_code in (200, 403, 409), approve_resp.text
        async with worker_db() as s:
            agent = await AgentCoreService.get_agent_by_id(s, agent_id)
            status, tags = agent.approval_status, agent.tags
        assert not (status == "active" and TAG in (tags or [])), (
            f"round {round_}: editor-approved agent carries {tags}"
        )
        if status == "active":
            assert check_id not in await _reaching(worker_db, agent_id)


# ── An editor's bulk delete job beside an admin's retype ───────────────────


async def test_an_editors_bulk_delete_spares_a_check_retyped_to_placed_synthetic(
    worker_db, client, monkeypatch
) -> None:
    """An editor queues a bulk delete over the admin API of an http check;
    before the job holds its rows, an admin retypes the check to a replicate
    synthetic (committed). The job, run as the editor, must leave it."""
    owner = await _agent(worker_db, tags=["role:other"])
    async with worker_db() as s:
        check = make_check(agent_id=owner)
        s.add(check)
        await s.commit()
        check_id = check.id
    editor = await _token(worker_db, "editor", FULL)
    resp = await client.post(
        f"{CHECKS}/bulk/delete", json={"check_ids": [str(check_id)]}, headers=editor
    )
    assert resp.status_code == 202, resp.text

    original = CheckCRUD.get_with_agent_by_ids
    raced = {"done": False}

    async def read_then_retype(db, ids):
        found = await original(db, ids)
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
        CheckCRUD, "get_with_agent_by_ids", staticmethod(read_then_retype)
    )
    async with worker_db() as s:
        outcome = await CheckCoreService.bulk_delete(
            s, [check_id], actor_is_admin=False
        )
        await s.commit()
    assert raced["done"]
    async with worker_db() as s:
        assert await s.get(Check, check_id) is not None, outcome


# ── An admin's single write of a check placed by selector ─────────────────────


async def _placed_pair(worker_db) -> tuple[UUID, UUID]:
    owner = await _agent(worker_db, tags=["role:other"])
    synthetic = await _synthetic(worker_db, owner, "replicate", {"tags": [TAG]})
    async with worker_db() as s:
        parent = make_check(agent_id=owner)
        s.add(parent)
        await s.commit()
        return synthetic, parent.id


async def _runs_beside_the_placement_lock(worker_db, write) -> bool:
    """Whether `write` (an admin's write of a replicate synthetic check)
    finished while another transaction held the placement lock."""
    async with worker_db() as holder:
        assert await CheckCRUD.hold_placement(holder)
        task = asyncio.create_task(write())
        await asyncio.sleep(1.5)
        finished = task.done()
        await holder.commit()
    await asyncio.wait_for(task, 15)
    return finished


async def test_an_admins_single_disable_waits_for_the_placement_lock(
    worker_db,
) -> None:
    synthetic, _ = await _placed_pair(worker_db)

    async def write() -> None:
        async with worker_db() as s:
            await CheckCoreService.update_check(
                s, synthetic, CheckUpdate(enabled=False), actor_is_admin=True
            )
            await s.commit()

    assert not await _runs_beside_the_placement_lock(worker_db, write)
