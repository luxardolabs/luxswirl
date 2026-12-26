"""A run asked for before an edit, a move or a retype, and taken after it."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.check_run_model import CheckRun
from app.models.enum_model import CheckType
from fixtures.check_runs import CHECKS, KEY, add_agent, api, orders, token_of
from fixtures.envelope import api_body
from fixtures.factories import make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _saved(db: AsyncSession, agent_id: Any) -> Check:
    check = make_check(agent_id=agent_id, check_type="tcp", target="93.184.216.34:1")
    db.add(check)
    await db.flush()
    return check


@pytest.mark.parametrize("edited", [False, True], ids=["control", "edited"])
async def test_an_edit_before_the_claim(db: AsyncSession, edited: bool) -> None:
    agent = await add_agent(db)
    check = await _saved(db, agent.id)
    editor = await token_of(db, "editor")
    want = "93.184.216.34:1"
    async with api() as client:
        asked = await client.post(f"{CHECKS}/{check.id}/run", json={}, headers=editor)
        assert asked.status_code == 202, asked.text
        if edited:
            want = "93.184.216.34:2"
            done = await client.patch(
                f"{CHECKS}/{check.id}", json={"target": want}, headers=editor
            )
            assert done.status_code == 200, done.text
        (order,) = await orders(client, agent.id)
        sent = await client.post(
            "/api/v1/agent/reports",
            json={
                "agent_id": str(agent.id),
                "checks": [
                    {
                        "check_id": str(check.id),
                        "timestamp": utc_now().isoformat(),
                        "display_name": check.display_name,
                        "check_type": "tcp",
                        "target": order["check"]["target"],
                        "success": False,
                        "error": f"refused by {order['check']['target']}",
                    }
                ]
                if order["report"]
                else [],
            },
            headers={"Authorization": f"Bearer {KEY}"},
        )
        assert sent.status_code == 202, sent.text
    errors = (await db.scalars(select(CheckResult.error))).all()
    # What is stored as the check's own is a run of the check as it is saved.
    assert all(error == f"refused by {want}" for error in errors), errors
    assert edited or errors


@pytest.mark.parametrize("moved", [False, True], ids=["control", "moved"])
async def test_a_move_before_the_claim(db: AsyncSession, moved: bool) -> None:
    agent, other = await add_agent(db), await add_agent(db)
    check = await _saved(db, agent.id)
    editor = await token_of(db, "editor")
    async with api() as client:
        asked = await client.post(f"{CHECKS}/{check.id}/run", json={}, headers=editor)
        run_id = api_body(asked)["id"]
        if moved:
            check.agent_id = other.id
            await db.flush()
        taken = await orders(client, agent.id)
        run = api_body(await client.get(f"{CHECKS}/runs/{run_id}", headers=editor))
    # An agent that no longer runs it could not store its result: it is not asked to.
    assert (len(taken), run["stored"]) == ((0, False) if moved else (1, True))
    assert moved is (run["status"] == "failed" and "Run it again" in run["error"])


async def test_one_made_synthetic_before_the_claim_is_not_run(
    db: AsyncSession,
) -> None:
    """An editor asked, who may run no script."""
    agent = await add_agent(db)
    check = await _saved(db, agent.id)
    editor = await token_of(db, "editor")
    async with api() as client:
        asked = await client.post(f"{CHECKS}/{check.id}/run", json={}, headers=editor)
        assert asked.status_code == 202
        check.check_type = CheckType.SYNTHETIC
        check.script_code = "async def run_check(page):\n    return {}\n"
        await db.flush()
        assert await orders(client, agent.id) == []


async def test_one_given_more_time_before_the_claim_is_waited_for_as_long(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db)
    check = await _saved(db, agent.id)
    editor = await token_of(db, "editor")
    async with api() as client:
        await client.post(f"{CHECKS}/{check.id}/run", json={}, headers=editor)
        check.timeout_seconds = 300
        await db.flush()
        assert len(await orders(client, agent.id)) == 1
    run = await db.scalar(select(CheckRun).execution_options(populate_existing=True))
    assert run is not None and run.started_at is not None
    assert run.expires_at - run.started_at > timedelta(seconds=300)
