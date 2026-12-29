"""A run is not lost to an agent that has gone, nor to another user's long ones, nor to
another run's trouble; and one asked for with a token ends with the token."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.crud.check_run_crud import CheckRunCRUD
from app.main import app
from app.models.api_token_model import ApiToken
from app.models.check_run_model import CheckRun
from app.models.enum_model import CheckRunStatus
from app.models.user_model import User
from app.services.core.check_run_core_service import LOST, cleanup_check_runs
from cryptography.fernet import Fernet
from fixtures.check_runs import (
    CHECKS,
    KEY,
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
from fixtures.factories import make_check
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration
TARGET = "https://93.184.216.34/"
SCRIPT = 'async def run_check(page):\n    return {"status": "success"}\n'


async def _ask(
    client: AsyncClient, agent_id: UUID, who: dict[str, str], **fields: Any
) -> dict[str, Any]:
    body = http_body(agent_id, **{"target": TARGET, **fields})
    asked = await client.post(f"{CHECKS}/test", json=body, headers=who)
    assert asked.status_code == 202, asked.text
    run: dict[str, Any] = api_body(asked)
    return run


@asynccontextmanager
async def _real_server() -> AsyncIterator[int]:
    """The app behind a real socket, where a closed connection is one."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_config=None)
    )
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(20):
        while not server.started:
            await asyncio.sleep(0.02)
    yield server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    await asyncio.wait_for(serving, 20)


@pytest.mark.parametrize("restarts", [0, 1, 2])
async def test_an_agent_that_has_gone_is_handed_nothing(
    worker_db: async_sessionmaker[AsyncSession], restarts: int
) -> None:
    async with worker_db() as db:
        agent_id = (await add_agent(db)).id
        who = await token_of(db, "editor")
        await db.commit()
    host = settings.allowed_hosts[0]
    path = f"/api/v1/agent/check-runs/claim?agent_id={agent_id}&limit=2"
    async with _real_server() as port:
        for _ in range(restarts):
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                f"POST {path}&wait=20 HTTP/1.1\r\nHost: {host}\r\n"
                f"Authorization: Bearer {KEY}\r\nContent-Length: 0\r\n\r\n".encode()
            )
            await writer.drain()
            await asyncio.sleep(0.5)
            writer.close()
            await writer.wait_closed()
        async with AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers={"Host": host}, timeout=30
        ) as client:
            run = await _ask(client, agent_id, who)
            # Longer than a waiting request takes to look again.
            await asyncio.sleep(1.5)
            taken = await client.post(
                f"{path}&wait=5", headers={"Authorization": f"Bearer {KEY}"}
            )
    assert [order["run_id"] for order in api_body(taken)["runs"]] == [run["id"]]


async def test_a_user_holds_one_place_of_an_agents(db: AsyncSession) -> None:
    agent = await add_agent(db)
    one, two = await token_of(db, "editor"), await token_of(db, "editor")
    async with api() as client:
        first = await _ask(client, agent.id, one, timeout_seconds=300)
        second = await _ask(client, agent.id, one)
        theirs = await _ask(client, agent.id, two)
        taken = [order["run_id"] for order in await orders(client, agent.id)]
        assert taken == [first["id"], theirs["id"]]
        assert await orders(client, agent.id) == []
        await answer(client, first["id"], PASSED)
        (next_one,) = await orders(client, agent.id)
    assert next_one["run_id"] == second["id"]


async def test_a_run_waits_for_what_goes_before_it(db: AsyncSession) -> None:
    """It is not given up while its agent is busy with runs it may have to wait for."""
    agent = await add_agent(db)
    askers = [await token_of(db, "editor") for _ in range(3)]
    async with api() as client:
        for who in askers[:2]:
            await _ask(client, agent.id, who, timeout_seconds=300)
        assert len(await orders(client, agent.id)) == 2
        ids = [
            UUID((await _ask(client, agent.id, who))["id"])
            for who in (askers[2], askers[0])
        ]
    waits = [
        run.expires_at - run.requested_at
        for run in await db.scalars(select(CheckRun).where(CheckRun.id.in_(ids)))
    ]
    assert len(waits) == 2 and min(waits) > timedelta(seconds=360)
    assert max(waits) < timedelta(seconds=900)


async def test_a_run_behind_other_users_waits_for_them_too(db: AsyncSession) -> None:
    agent = await add_agent(db)
    async with api() as client:
        for asked in range(4):
            who = await token_of(db, "editor")
            await _ask(client, agent.id, who, timeout_seconds=300)
            if asked == 1:
                assert len(await orders(client, agent.id)) == 2
        last = await _ask(client, agent.id, await token_of(db, "editor"))
    run = await db.get_one(CheckRun, UUID(last["id"]))
    waits = run.expires_at - run.requested_at
    assert timedelta(minutes=10) < waits <= timedelta(minutes=31)


async def test_a_deadline_does_not_grow_with_every_ask(db: AsyncSession) -> None:
    """A script that always has its next run waiting behind the one in hand."""
    agent = await add_agent(db)
    who = await token_of(db, "editor")
    async with api() as client:
        before = await _ask(client, agent.id, who)
        for _ in range(10):
            latest = await _ask(client, agent.id, who)
            assert len(await orders(client, agent.id)) == 1
            await answer(client, before["id"], PASSED)
            before = latest
    run = await db.get_one(CheckRun, UUID(before["id"]))
    assert run.expires_at - run.requested_at < timedelta(minutes=5)


@pytest.mark.parametrize(
    ("again", "uptime"),
    [(True, 3), (True, 365 * 24 * 3600), (False, 3)],
    ids=["restarted", "restarted-with-a-wrong-clock", "same-process"],
)
async def test_a_restarted_agents_run_ends_at_its_first_heartbeat(
    db: AsyncSession, again: bool, uptime: int
) -> None:
    """Its user's next run does not wait for the lost one's time to pass."""
    run_id = uuid4()
    agent = await add_agent(db, agent_run_id=str(run_id))
    one, two = await token_of(db, "editor"), await token_of(db, "editor")
    async with api() as client:
        lost = await _ask(client, agent.id, one, timeout_seconds=300)
        await orders(client, agent.id)
        await db.execute(
            update(CheckRun).values(started_at=utc_now() - timedelta(minutes=1))
        )
        # Handed to the new process already, before its first heartbeat was read.
        fresh = await _ask(client, agent.id, two)
        await orders(client, agent.id)
        beat = await client.post(
            "/api/v1/agent/heartbeat",
            json={
                "agent_id": str(agent.id),
                "timestamp": utc_now().isoformat(),
                "agent_run_id": str(uuid4() if again else run_id),
                "uptime_seconds": uptime,
            },
            headers={"Authorization": f"Bearer {KEY}"},
        )
        assert beat.status_code == 200, beat.text
        ended = [
            api_body(await client.get(f"{CHECKS}/runs/{run['id']}", headers=who))
            for run, who in ((lost, one), (fresh, two))
        ]
    assert [run["status"] for run in ended] == (
        ["failed", "running"] if again else ["running", "running"]
    )
    assert ("restarted" in (ended[0]["error"] or "")) is again


@pytest.mark.parametrize("ended", ["revoked_at", "expires_at", None])
async def test_a_run_ends_with_the_token_it_was_asked_with(
    db: AsyncSession, ended: str | None
) -> None:
    agent = await add_agent(db)
    admin = await token_of(db, "admin")
    async with api() as client:
        await _ask(client, agent.id, admin, check_type="synthetic", script_code=SCRIPT)
        if ended:
            await db.execute(update(ApiToken).values({ended: utc_now()}))
        taken = await orders(client, agent.id)
    assert len(taken) == (0 if ended else 1)
    run = (
        await db.scalars(select(CheckRun).execution_options(populate_existing=True))
    ).one()
    assert run.body is None
    assert run.status == (CheckRunStatus.FAILED if ended else CheckRunStatus.RUNNING)


async def test_a_body_that_does_not_decrypt_is_its_own_runs_failure(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db)
    one, two = await token_of(db, "editor"), await token_of(db, "editor")
    async with api() as client:
        bad = await _ask(client, agent.id, one)
        good = await _ask(client, agent.id, two)
        foreign = Fernet(Fernet.generate_key()).encrypt(b'{"a": 1}').decode()
        await db.execute(
            text("UPDATE check_runs SET body = :body WHERE id = :id"),
            {"body": foreign, "id": bad["id"]},
        )
        url = f"{CHECKS}/runs/{bad['id']}"
        assert api_body(await client.get(url, headers=one))["status"] == "waiting"
        assert [r["run_id"] for r in await orders(client, agent.id)] == [good["id"]]
        read = api_body(await client.get(url, headers=one))
    assert (read["status"], read["error"]) == ("failed", LOST)


async def test_a_saved_check_that_does_not_decrypt_fails_alone(
    db: AsyncSession,
) -> None:
    """Another agent's, that this one runs too: with one of its own, an agent's every
    request fails."""
    owner = await add_agent(db, tags=["x"])
    agent = await add_agent(db, tags=["x"])
    check = make_check(
        agent_id=owner.id,
        target=TARGET,
        assignment_mode="replicate",
        agent_selector={"tags": ["x"]},
    )
    db.add(check)
    await db.flush()
    one, two = await token_of(db, "editor"), await token_of(db, "editor")
    async with api() as client:
        asked = await client.post(
            f"{CHECKS}/{check.id}/run", json={"agent_id": str(agent.id)}, headers=one
        )
        assert asked.status_code == 202, asked.text
        good = await _ask(client, agent.id, two)
        foreign = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
        await db.execute(
            text("UPDATE checks SET target = :target WHERE id = :id"),
            {"target": foreign, "id": check.id},
        )
        assert [r["run_id"] for r in await orders(client, agent.id)] == [good["id"]]
        url = f"{CHECKS}/runs/{api_body(asked)['id']}"
        assert api_body(await client.get(url, headers=one))["status"] == "failed"


async def test_the_cleanup_holds_no_run_while_it_deletes_others(
    worker_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's delete, which cascades to both kinds, gets in between."""
    now = utc_now()
    async with worker_db() as db:
        agent = await add_agent(db)
        await token_of(db, "editor")
        user_id = (await db.scalars(select(User.id))).one()

        def run(status: CheckRunStatus, expires_at: Any, **fields: Any) -> CheckRun:
            return CheckRun(
                agent_id=agent.id,
                requested_by=user_id,
                is_synthetic=False,
                timeout_seconds=5,
                status=status,
                requested_at=now - timedelta(hours=3),
                expires_at=expires_at,
                **fields,
            )

        ended = now - timedelta(hours=2)
        db.add(run(CheckRunStatus.FINISHED, ended, finished_at=ended))
        db.add(run(CheckRunStatus.WAITING, now - timedelta(seconds=1), body={"a": 1}))
        await db.commit()

    async def beside(db: AsyncSession, ended_before: Any) -> int:
        async with worker_db() as other, asyncio.timeout(3):
            await other.execute(delete(User).where(User.id == user_id))
            await other.commit()
        return await real(db, ended_before)

    real = CheckRunCRUD.delete_ended
    monkeypatch.setattr(CheckRunCRUD, "delete_ended", staticmethod(beside))
    assert await cleanup_check_runs() == {"deleted": 0}


async def test_the_page_offers_the_agents_of_a_check_several_run(
    db: AsyncSession,
) -> None:
    first = await add_agent(db, tags=["x"], agent_name="alpha <b>")
    second = await add_agent(db, tags=["x"], agent_name="beta")
    await add_agent(db, tags=["y"], agent_name="gamma")
    check = make_check(
        agent_id=first.id,
        assignment_mode="replicate",
        agent_selector={"tags": ["x"]},
    )
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as web, api() as client:
        offered = await web.post(f"/checks/{check.id}/run")
        assert offered.status_code == 200, offered.text
        for agent in (first, second):
            assert f'value="{agent.id}"' in offered.text
        assert "alpha &lt;b&gt;" in offered.text and "gamma" not in offered.text
        assert f'hx-post="/checks/{check.id}/run"' in offered.text
        ran = await web.post(
            f"/checks/{check.id}/run", data={"agent_id": str(second.id)}
        )
        assert ran.status_code == 200 and "every 1s" in ran.text, ran.text
        assert api_body(await claim(client, first.id))["runs"] == []
        (order,) = await orders(client, second.id)
    assert order["check"]["id"] == str(check.id)
