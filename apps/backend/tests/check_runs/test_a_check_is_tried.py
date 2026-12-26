"""A check is run once on an agent before it is saved: its result is answered, nothing
of it is stored as a result, and what it holds is gone once the agent has it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.datetime_utils import utc_now
from app.core.rate_limit import CHECK_RUNS_A_MINUTE
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.check_run_model import CheckRun
from app.models.enum_model import CheckRunStatus
from app.services.core.check_run_core_service import (
    KEPT_FOR,
    MAX_OPEN_RUNS,
    NOT_ANSWERED,
    NOT_TAKEN,
    cleanup_check_runs,
)
from app.shared.agent_protocol import FEATURE_CHECK_RUNS
from fixtures.check_runs import (
    CHECKS,
    FAILED,
    PASSED,
    add_agent,
    answer,
    api,
    claim,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MARK = "canary-in-the-body"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


async def _count(db: AsyncSession, model: type) -> int:
    return (await db.scalar(select(func.count()).select_from(model))) or 0


async def test_a_try_is_answered_and_nothing_is_saved(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")

    asked = await client.post(
        f"{CHECKS}/test",
        json=http_body(agent.id, expected_status=204, timeout_seconds=7),
        headers=editor,
    )
    assert asked.status_code == 202, asked.text
    run = api_body(asked)
    assert (run["status"], run["check_id"], run["stored"]) == ("waiting", None, False)

    (order,) = await orders(client, agent.id)
    assert (order["run_id"], order["report"]) == (run["id"], False)
    check = order["check"]
    assert (check["id"], check["check_type"], check["target"]) == (
        run["id"],
        "http",
        "https://example.com/health",
    )
    assert (check["expected_status"], check["timeout_seconds"]) == (204, 7)

    # Handed over once.
    assert await orders(client, agent.id) == []

    assert api_body(await answer(client, run["id"], FAILED)) == {"taken": True}
    ended = api_body(await client.get(f"{CHECKS}/runs/{run['id']}", headers=editor))
    assert ended["status"] == "finished"
    assert ended["result"]["success"] is False
    assert ended["result"]["error"] == "Expected 200, got 503"
    assert ended["result"]["http_status_code"] == 503
    # A second answer changes nothing.
    assert api_body(await answer(client, run["id"], PASSED)) == {"taken": False}

    assert await _count(db, Check) == 0
    assert await _count(db, CheckResult) == 0


async def test_the_body_is_encrypted_and_gone_once_taken(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    body = {
        "agent_id": str(agent.id),
        "display_name": "db",
        "check_type": "postgres",
        "target": "postgres",
        "connection_string": f"postgresql://u:{MARK}@db.example.com/x",
        "query": "select 1",
    }
    asked = await client.post(
        f"{CHECKS}/test", json=body, headers=await token_of(db, "editor")
    )
    assert asked.status_code == 202, asked.text
    assert MARK not in asked.text

    stored = await db.scalar(text("SELECT body FROM check_runs"))
    assert stored and MARK not in stored
    (order,) = await orders(client, agent.id)
    assert MARK in order["check"]["connection_string"]
    assert await db.scalar(text("SELECT body FROM check_runs")) is None


async def test_the_agent_hears_that_a_run_waits(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    key = {"Authorization": "Bearer the-agents-own-key"}

    async def told() -> tuple[bool, bool]:
        report = await client.post(
            "/api/v1/agent/reports",
            json={"agent_id": str(agent.id), "checks": []},
            headers=key,
        )
        beat = await client.post(
            "/api/v1/agent/heartbeat",
            json={
                "agent_id": str(agent.id),
                "timestamp": utc_now().isoformat(),
                "status": "online",
                "features": agent.features,
            },
            headers=key,
        )
        assert (report.status_code, beat.status_code) == (202, 200), beat.text
        return (
            api_body(report)["check_runs_waiting"],
            api_body(beat)["check_runs_waiting"],
        )

    assert await told() == (False, False)
    await client.post(
        f"{CHECKS}/test", json=http_body(agent.id), headers=await token_of(db, "editor")
    )
    assert await told() == (True, True)
    await orders(client, agent.id)
    assert await told() == (False, False)


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        ({"approval_status": "paused"}, "paused"),
        ({"last_seen": utc_now() - timedelta(hours=1)}, "offline"),
        ({"status": "offline"}, "offline"),
        ({"features": ["accepted-statuses"]}, "update it"),
        ({"features": None}, "update it"),
        ({"features": [FEATURE_CHECK_RUNS]}, "accepted statuses"),
    ],
    ids=["paused", "silent", "stopped", "older", "names-none", "cannot-judge"],
)
async def test_an_agent_that_cannot_run_it_is_refused_at_once(
    db: AsyncSession, client: AsyncClient, fields: dict[str, object], says: str
) -> None:
    agent = await add_agent(db, **fields)
    refused = await client.post(
        f"{CHECKS}/test",
        json=http_body(agent.id, accepted_statuses=["2xx", "401"]),
        headers=await token_of(db, "editor"),
    )
    assert refused.status_code == 422, refused.text
    assert says in refused.json()["message"]
    assert await _count(db, CheckRun) == 0


async def test_the_addresses_are_judged_as_at_a_save(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    refused = await client.post(
        f"{CHECKS}/test",
        json=http_body(agent.id, target="http://169.254.169.254/latest/meta-data"),
        headers=await token_of(db, "editor"),
    )
    assert refused.status_code == 422, refused.text
    assert "metadata" in refused.json()["message"]
    assert await _count(db, CheckRun) == 0


async def test_a_run_nobody_takes_or_answers_is_given_up(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    waits, runs = [
        api_body(
            await client.post(
                f"{CHECKS}/test", json=http_body(agent.id), headers=editor
            )
        )["id"]
        for _ in range(2)
    ]
    await db.execute(
        update(CheckRun)
        .where(CheckRun.id == UUID(runs))
        .values(status=CheckRunStatus.RUNNING)
    )
    await db.execute(update(CheckRun).values(expires_at=utc_now()))

    for run_id, says in ((waits, NOT_TAKEN), (runs, NOT_ANSWERED)):
        ended = api_body(await client.get(f"{CHECKS}/runs/{run_id}", headers=editor))
        assert (ended["status"], ended["error"]) == ("failed", says)
    assert await orders(client, agent.id) == []
    assert api_body(await answer(client, runs, PASSED)) == {"taken": False}


async def test_the_cleanup_clears_the_body_then_deletes_the_run(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    await client.post(
        f"{CHECKS}/test", json=http_body(agent.id), headers=await token_of(db, "editor")
    )
    assert await cleanup_check_runs() == {"deleted": 0}
    assert await db.scalar(text("SELECT body IS NOT NULL FROM check_runs"))

    await db.execute(update(CheckRun).values(expires_at=utc_now()))
    assert await cleanup_check_runs() == {"deleted": 0}
    assert await db.scalar(text("SELECT body IS NULL FROM check_runs"))

    await db.execute(
        update(CheckRun).values(expires_at=utc_now() - KEPT_FOR - timedelta(seconds=1))
    )
    assert await cleanup_check_runs() == {"deleted": 1}


async def test_a_user_and_an_agent_have_only_so_many(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    codes = [
        (
            await client.post(
                f"{CHECKS}/test", json=http_body(agent.id), headers=editor
            )
        ).status_code
        for _ in range(CHECK_RUNS_A_MINUTE + 1)
    ]
    assert codes[:MAX_OPEN_RUNS] == [202] * MAX_OPEN_RUNS
    assert set(codes[MAX_OPEN_RUNS:]) == {429}
    # The user's own count: another agent is no way round it.
    other = await add_agent(db)
    past = await client.post(f"{CHECKS}/test", json=http_body(other.id), headers=editor)
    assert past.status_code == 429
    assert int(past.headers["Retry-After"]) >= 1


async def test_an_answer_that_is_no_result_fails_the_run(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    run = api_body(
        await client.post(f"{CHECKS}/test", json=http_body(agent.id), headers=editor)
    )
    await orders(client, agent.id)
    assert (await answer(client, run["id"], {"success": "maybe"})).status_code == 200
    ended = api_body(await client.get(f"{CHECKS}/runs/{run['id']}", headers=editor))
    assert ended["status"] == "failed"
    assert ended["result"] is None and ended["error"]


async def test_another_agent_answers_for_none(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent, other = await add_agent(db), await add_agent(db, api_key_hash=None)
    editor = await token_of(db, "editor")
    run = api_body(
        await client.post(f"{CHECKS}/test", json=http_body(agent.id), headers=editor)
    )
    assert (await claim(client, other.id)).status_code == 401
    wrong = await client.post(
        f"/api/v1/agent/check-runs/{run['id']}/result",
        json={"result": PASSED},
        headers={"Authorization": "Bearer not-it"},
    )
    assert wrong.status_code == 401
    # Nor before it was handed over.
    assert api_body(await answer(client, run["id"], PASSED)) == {"taken": False}
