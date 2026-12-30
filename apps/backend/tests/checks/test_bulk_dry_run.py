"""`dry_run` on an import and on each bulk action judges the call as the real one does,
says so check by check, and leaves nothing behind: no row, no lock, no job."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_handlers import register_all
from app.background.maintenance_worker import process_next_job
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.check_crud import CheckCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.base_model import Base
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.admin_check_schema import AdminBulkChecks
from app.services.core.check_dry_run_core_service import CheckDryRunCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_alert, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

pytestmark = pytest.mark.integration

# What a call writes beside its work: who called, and when the token was last used.
_OF_THE_CALL = {"audit_mcp_tool_calls", "audit_api_calls", "api_tokens"}


async def _stored(maker) -> dict[str, list[str]]:
    """Every row of every table but the call's own, as text."""
    async with maker() as s:
        return {
            table.name: sorted(
                (
                    await s.execute(text(f'SELECT t::text FROM "{table.name}" t'))
                ).scalars()
            )
            for table in Base.metadata.sorted_tables
            if table.name not in _OF_THE_CALL
        }


async def _token(maker, role: str = "admin", scopes: tuple[str, ...] = ("*",)) -> str:
    async with maker() as s:
        _, token = await make_mcp_token(s, role, list(scopes))
        await s.commit()
    return token


async def _call(token: str, tool: str, arguments: dict[str, Any]) -> Any:
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


async def _dry(maker, token: str, tool: str, arguments: dict[str, Any]) -> Any:
    """The tool's dry run, held to leaving every table as it was."""
    before = await _stored(maker)
    told = await _call(token, tool, {**arguments, "dry_run": True})
    assert await _stored(maker) == before
    assert told["dry_run"] is True
    return told


async def _ran(maker, job: dict[str, Any]) -> dict[str, Any]:
    """The progress of the job a real call queued, once it has run."""
    register_all()
    assert await process_next_job()
    async with maker() as s:
        row = await s.get(MaintenanceJob, UUID(job["id"]))
        assert row is not None
        return row.progress or {}


async def _fleet(maker) -> dict[str, UUID]:
    """Agent `a` with a chain web <- api <- db, and agent `b`, which has a `db` too."""
    async with maker() as s:
        a, b = make_agent(), make_agent()
        s.add_all([a, b])
        await s.flush()
        web = make_check(agent_id=a.id, display_name="web", tags=["lab"])
        s.add(web)
        await s.flush()
        api = make_check(
            agent_id=a.id, display_name="api", tags=["lab"], depends_on_check_id=web.id
        )
        s.add(api)
        await s.flush()
        db_ = make_check(
            agent_id=a.id, display_name="db", tags=["lab"], depends_on_check_id=api.id
        )
        s.add_all([db_, make_check(agent_id=b.id, display_name="db")])
        await s.commit()
        return {"a": a.id, "b": b.id, "web": web.id, "api": api.id, "db": db_.id}


def _by_name(told: dict[str, Any]) -> dict[str, str]:
    return {check["name"]: check["outcome"] for check in told["checks"]}


def _reasons(told: dict[str, Any]) -> list[str]:
    return [check["reason"] for check in told["checks"] if check["reason"]]


BY_TAG = {"filters": {"tag": "lab"}, "expected_count": 3}


@pytest.mark.parametrize("enabled", [False, True])
async def test_a_dry_switch_names_the_checks_the_real_one_switches(
    worker_db, enabled: bool
) -> None:
    await _fleet(worker_db)
    token = await _token(worker_db, "editor")
    tool = "bulk_enable_checks" if enabled else "bulk_disable_checks"
    told = await _dry(worker_db, token, tool, BY_TAG)
    outcome = "enable" if enabled else "disable"
    assert _by_name(told) == {"web": outcome, "api": outcome, "db": outcome}

    done = await _call(token, tool, BY_TAG)
    assert done == {key: told[key] for key in done}
    assert done["success_count"] == 3


async def test_a_dry_change_refuses_the_checks_the_real_one_refuses(worker_db) -> None:
    fleet = await _fleet(worker_db)
    token = await _token(worker_db, "editor")
    move = {**BY_TAG, "agent_id": str(fleet["b"])}
    told = await _dry(worker_db, token, "bulk_update_checks", move)
    assert _by_name(told) == {"web": "update", "api": "update", "db": "refuse"}

    progress = await _ran(worker_db, await _call(token, "bulk_update_checks", move))
    assert (told["success_count"], told["failure_count"]) == (2, 1)
    assert (progress["success_count"], progress["failure_count"]) == (2, 1)
    assert told["errors"] == progress["errors"] == _reasons(told)


async def test_a_dry_delete_says_what_goes_and_how_many_move_up(worker_db) -> None:
    fleet = await _fleet(worker_db)
    token = await _token(worker_db, "editor")
    one = {"check_ids": [str(fleet["api"])]}
    told = await _dry(worker_db, token, "bulk_delete_checks", one)
    assert _by_name(told) == {"api": "delete"}

    progress = await _ran(worker_db, await _call(token, "bulk_delete_checks", one))
    assert told["moved_up_count"] == progress["moved_up_count"] == 1
    assert told["success_count"] == progress["success_count"] == 1
    async with worker_db() as s:
        assert await s.get(Check, fleet["api"]) is None


async def test_a_dry_delete_moves_no_agent(worker_db) -> None:
    """The real one moves the agents that depend on a check before all else, in a
    transaction of its own that nothing takes back."""
    fleet = await _fleet(worker_db)
    token = await _token(worker_db, "editor")

    async def parent() -> UUID | None:
        async with worker_db() as s:
            return (await s.get_one(Agent, fleet["b"])).depends_on_check_id

    async with worker_db() as s:
        (await s.get_one(Agent, fleet["b"])).depends_on_check_id = fleet["api"]
        await s.commit()
    one = {"check_ids": [str(fleet["api"])]}
    await _dry(worker_db, token, "bulk_delete_checks", one)
    assert await parent() == fleet["api"]

    await _ran(worker_db, await _call(token, "bulk_delete_checks", one))
    assert await parent() == fleet["web"]


async def test_a_dry_create_names_and_refuses_as_the_real_one(worker_db) -> None:
    fleet = await _fleet(worker_db)
    token = await _token(worker_db, "editor")
    async with worker_db() as s:
        alert = make_alert()
        s.add(alert)
        await s.commit()
        alert_id = str(alert.id)
    create = {
        "agent_id": str(fleet["a"]),
        "items": [
            {"url": "https://127.0.0.1/health", "display_name": "web"},
            {"url": "tcp://user:hunter2@127.0.0.1/x"},
            {"url": "tcp://127.0.0.1:22"},
        ],
        "alert_ids": [alert_id],
    }
    told = await _dry(worker_db, token, "bulk_create_checks", create)
    assert [c["outcome"] for c in told["checks"]] == ["refuse", "create", "create"]
    assert "hunter2" not in str(told)

    progress = await _ran(worker_db, await _call(token, "bulk_create_checks", create))
    assert (told["success_count"], told["failure_count"]) == (2, 1)
    assert progress["success_count"] == 2
    assert told["errors"] == progress["errors"]
    async with worker_db() as s:
        made = set(
            await s.scalars(
                select(Check.display_name).where(Check.agent_id == fleet["a"])
            )
        )
    named = {c["name"] for c in told["checks"] if c["outcome"] == "create"}
    assert named == made - {"web", "api", "db"}


@pytest.mark.parametrize("mode", ["merge", "replace"])
async def test_a_dry_import_judges_every_entry_as_the_real_one(
    worker_db, mode: str
) -> None:
    fleet = await _fleet(worker_db)
    token = await _token(worker_db)
    ping = {"check_type": "ping", "target": "127.0.0.1"}
    entries = {
        "agent_id": str(fleet["a"]),
        "mode": mode,
        "checks": [
            {"name": "web", "interval": 300, **ping},
            {"name": "new", "depends_on": "later", **ping},
            {"name": "later", **ping},
            {"name": "orphan", "depends_on": "nowhere", **ping},
            {"name": "refused", "check_type": "tcp", "target": "127.0.0.1"},
        ],
    }
    told = await _dry(worker_db, token, "import_checks", entries)
    assert _by_name(told) == {
        "web": "skip" if mode == "merge" else "update",
        "new": "create",
        "later": "create",
        "orphan": "create",
        "refused": "refuse",
    }
    assert "nowhere" in next(
        c["reason"] for c in told["checks"] if c["name"] == "orphan"
    )

    progress = await _ran(worker_db, await _call(token, "import_checks", entries))
    assert told["success_count"] == progress["created"] + progress["updated"]
    assert told["skipped_count"] == progress["skipped"]
    assert told["failure_count"] == progress["failure_count"] == 1
    assert told["errors"] == progress["errors"]


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("bulk_enable_checks", {}),
        ("bulk_disable_checks", {}),
        ("bulk_update_checks", {"interval_seconds": 300}),
        ("bulk_delete_checks", {}),
    ],
)
async def test_what_refuses_the_whole_call_refuses_its_dry_run(
    worker_db, tool: str, extra: dict[str, Any]
) -> None:
    fleet = await _fleet(worker_db)
    async with worker_db() as s:
        script = make_check(
            agent_id=fleet["a"], check_type="synthetic", target="https://a.example"
        )
        s.add(script)
        await s.commit()
        script_id = str(script.id)
    token = await _token(worker_db, "editor")
    before = await _stored(worker_db)
    async with mcp_client(token) as mcp:
        for selection in (
            {"filters": {"tag": "lab"}, "expected_count": 2},
            {"check_ids": [str(uuid4())]},
            {"check_ids": [str(fleet["web"]), script_id]},
        ):
            real = await mcp.refused(tool, {**selection, **extra})
            dry = await mcp.refused(tool, {**selection, **extra, "dry_run": True})
            assert dry == real
    assert await _stored(worker_db) == before


async def test_a_dry_create_with_an_alert_needs_the_alerts_scope(worker_db) -> None:
    fleet = await _fleet(worker_db)
    token = await _token(worker_db, "editor", ("checks:write",))
    async with mcp_client(token) as mcp:
        refused = await mcp.refused(
            "bulk_create_checks",
            {
                "agent_id": str(fleet["a"]),
                "items": [{"url": "https://127.0.0.1"}],
                "alert_ids": [str(uuid4())],
                "dry_run": True,
            },
        )
    assert "alerts:write" in refused


async def test_a_dry_run_lists_so_many_checks_and_counts_the_rest(worker_db) -> None:
    """An AI client reads the refused ones first, and how many are not listed."""
    fleet = await _fleet(worker_db)
    async with worker_db() as s:
        s.add_all(
            make_check(agent_id=fleet["a"], display_name=f"n{n:03}", tags=["many"])
            for n in range(230)
        )
        s.add(make_check(agent_id=fleet["b"], display_name="n229"))
        await s.commit()
    told = await _dry(
        worker_db,
        await _token(worker_db, "editor"),
        "bulk_update_checks",
        {
            "filters": {"tag": "many"},
            "expected_count": 230,
            "agent_id": str(fleet["b"]),
        },
    )
    assert (told["success_count"], told["failure_count"]) == (229, 1)
    assert len(told["checks"]) == 200
    assert told["not_listed_count"] == 30
    assert (told["checks"][0]["name"], told["checks"][0]["outcome"]) == (
        "n229",
        "refuse",
    )


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


@pytest.mark.parametrize(
    ("path", "extra"),
    [
        ("checks/bulk/enable", {}),
        ("checks/bulk/disable", {}),
        ("checks/bulk/delete", {}),
        ("checks/bulk/modify", {"interval_seconds": 300}),
    ],
)
async def test_the_admin_api_answers_a_dry_run_with_200(
    worker_db, client: AsyncClient, path: str, extra: dict[str, Any]
) -> None:
    fleet = await _fleet(worker_db)
    headers = {"Authorization": f"Bearer {await _token(worker_db, 'editor')}"}
    before = await _stored(worker_db)

    answer = await client.post(
        f"/api/v1/admin/{path}",
        json={"check_ids": [str(fleet["web"])], "dry_run": True, **extra},
        headers=headers,
    )

    assert answer.status_code == 200, answer.text
    body = api_body(answer)
    assert (body["dry_run"], body["success_count"]) == (True, 1)
    assert [c["check_id"] for c in body["checks"]] == [str(fleet["web"])]
    assert await _stored(worker_db) == before


async def test_the_admin_api_answers_a_dry_create_and_import_with_200(
    worker_db, client: AsyncClient
) -> None:
    fleet = await _fleet(worker_db)
    headers = {"Authorization": f"Bearer {await _token(worker_db)}"}
    before = await _stored(worker_db)
    agent = str(fleet["a"])

    created = await client.post(
        "/api/v1/admin/checks/bulk/create",
        json={
            "agent_id": agent,
            "items": [{"url": "https://127.0.0.1"}],
            "dry_run": True,
        },
        headers=headers,
    )
    imported = await client.post(
        f"/api/v1/admin/agents/{agent}/checks/import",
        json={
            "checks": [{"name": "x", "check_type": "ping", "target": "127.0.0.1"}],
            "dry_run": True,
        },
        headers=headers,
    )

    for answer in (created, imported):
        assert answer.status_code == 200, answer.text
        (check,) = api_body(answer)["checks"]
        assert (check["outcome"], check["check_id"]) == ("create", None)
    assert await _stored(worker_db) == before


async def test_a_dry_run_gives_its_locks_back_at_once(worker_db) -> None:
    """Read inside the transaction it ran in, before that ends: another session takes
    every row and name it held."""
    fleet = await _fleet(worker_db)
    async with worker_db() as s, worker_db() as other:
        told = await CheckDryRunCoreService.delete(
            s,
            AdminBulkChecks(check_ids=[fleet["web"], fleet["api"]]),
            actor_is_admin=True,
        )
        assert told.success_count == 2
        held = await s.scalar(
            text(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
        )
        assert held == 0
        await other.execute(
            select(Check.id).where(Check.id.in_(fleet.values())).with_for_update()
        )
        assert await CheckCRUD.hold_bulk_check_writes(other)
