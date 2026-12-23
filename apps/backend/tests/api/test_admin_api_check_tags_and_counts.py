"""A check's tags added and removed without naming the rest, and checks counted.

`tags` replaces a check's whole list; `add_tags` and `remove_tags` change only the tags
they name, on the check as its row is held, for one check or for a bulk selection.
`GET /checks/count` counts what the list's filters match, and the tags those carry.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.background.maintenance_handlers import bulk_check_modify
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.base_schema import MAX_TAGS
from app.schemas.check_schema import CheckUpdate
from app.schemas.check_tag_edit_schema import TagEdit
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _as(db: AsyncSession, role: str) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _agent(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _check(db: AsyncSession, agent_id: UUID, **fields: Any) -> UUID:
    check = make_check(agent_id=agent_id, **fields)
    db.add(check)
    await db.flush()
    return check.id


async def _tags(db: AsyncSession, check_id: UUID) -> list[str] | None:
    db.expire_all()
    return await db.scalar(select(Check.tags).where(Check.id == check_id))


async def _run(db: AsyncSession, job_id: str) -> dict[str, Any]:
    job = await db.get(MaintenanceJob, UUID(job_id))
    assert job is not None
    await bulk_check_modify.handle(db, job)
    await db.flush()
    db.expire_all()
    progress = await db.scalar(
        select(MaintenanceJob.progress).where(MaintenanceJob.id == UUID(job_id))
    )
    assert progress is not None
    return dict(progress)


async def _bulk(
    db: AsyncSession, client: AsyncClient, token: dict[str, str], body: dict[str, Any]
) -> dict[str, Any]:
    queued = await client.post(f"{CHECKS}/bulk/modify", json=body, headers=token)
    assert queued.status_code == 202, queued.text
    return await _run(db, api_body(queued)["id"])


# ── Tags ────────────────────────────────────────────────────────────────────


async def test_a_bulk_modify_adds_and_removes_tags_and_keeps_the_rest(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    agent_id = await _agent(db)
    a = await _check(db, agent_id, tags=["prod", "old"])
    b = await _check(db, agent_id, tags=None)
    c = await _check(db, agent_id, tags=["core", "eu"])

    progress = await _bulk(
        db,
        client,
        editor,
        {
            "check_ids": [str(i) for i in (a, b, c)],
            "add_tags": ["core", " net "],
            "remove_tags": ["old"],
        },
    )

    assert progress["success_count"] == 3
    assert await _tags(db, a) == ["prod", "core", "net"]
    assert await _tags(db, b) == ["core", "net"]
    assert await _tags(db, c) == ["core", "eu", "net"]


async def test_a_bulk_modify_replaces_tags(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    check = await _check(db, await _agent(db), tags=["a", "b"])

    await _bulk(db, client, editor, {"check_ids": [str(check)], "tags": ["c"]})
    assert await _tags(db, check) == ["c"]


async def test_a_bulk_move_changes_tags_with_it(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    check = await _check(db, await _agent(db), tags=["a", "b"])
    target = await _agent(db)

    await _bulk(
        db,
        client,
        editor,
        {
            "check_ids": [str(check)],
            "agent_id": str(target),
            "add_tags": ["c"],
            "remove_tags": ["a"],
        },
    )
    assert await _tags(db, check) == ["b", "c"]
    assert await db.scalar(select(Check.agent_id).where(Check.id == check)) == target


async def test_a_check_whose_tags_would_pass_the_limit_fails_alone(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    agent_id = await _agent(db)
    many = [f"t{n}" for n in range(MAX_TAGS)]
    full = await _check(db, agent_id, display_name="full", tags=many)
    room = await _check(db, agent_id, tags=[])

    progress = await _bulk(
        db,
        client,
        editor,
        {"check_ids": [str(full), str(room)], "add_tags": ["new"]},
    )

    assert (progress["success_count"], progress["failure_count"]) == (1, 1)
    assert progress["errors"] == [
        f"full would have {MAX_TAGS + 1} tags; a check has at most {MAX_TAGS}"
    ]
    assert await _tags(db, full) == many
    assert await _tags(db, room) == ["new"]


@pytest.mark.parametrize("path", ["bulk", "one"])
@pytest.mark.parametrize(
    "body",
    [
        {"tags": ["a"], "add_tags": ["b"]},
        {"tags": None, "remove_tags": ["b"]},
        {"add_tags": ["b"], "remove_tags": ["b "]},
        {"add_tags": ["two\nlines"]},
        {"add_tags": [f"t{n}" for n in range(MAX_TAGS + 1)]},
    ],
    ids=["replace-and-add", "clear-and-remove", "both-ways", "control", "too-many"],
)
async def test_a_tag_change_that_contradicts_itself_is_refused(
    db: AsyncSession, client: AsyncClient, body: dict[str, Any], path: str
) -> None:
    editor = await _as(db, "editor")
    check = await _check(db, await _agent(db), tags=["kept"])
    if path == "bulk":
        response = await client.post(
            f"{CHECKS}/bulk/modify",
            json={"check_ids": [str(check)], **body},
            headers=editor,
        )
    else:
        response = await client.patch(f"{CHECKS}/{check}", json=body, headers=editor)
    assert response.status_code == 422, response.text
    assert await _tags(db, check) == ["kept"]
    assert await db.scalar(select(func.count()).select_from(MaintenanceJob)) == 0


async def test_one_check_s_tags_are_added_and_removed(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    check = await _check(db, await _agent(db), tags=["a", "b"], interval_seconds=60)

    response = await client.patch(
        f"{CHECKS}/{check}",
        json={"add_tags": ["c", "b"], "remove_tags": ["a"], "interval_seconds": 90},
        headers=editor,
    )

    assert response.status_code == 200, response.text
    assert api_body(response)["tags"] == ["b", "c"]
    assert api_body(response)["interval_seconds"] == 90


async def test_an_editor_tags_no_synthetic_check(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    check = await _check(
        db,
        await _agent(db),
        check_type="synthetic",
        target="https://a.example",
        script_code="await page.goto('https://a.example')",
        tags=["a"],
    )
    one = await client.patch(
        f"{CHECKS}/{check}", json={"add_tags": ["b"]}, headers=editor
    )
    bulk = await client.post(
        f"{CHECKS}/bulk/modify",
        json={"check_ids": [str(check)], "add_tags": ["b"]},
        headers=editor,
    )
    assert (one.status_code, bulk.status_code) == (403, 403)
    assert await _tags(db, check) == ["a"]


@pytest.mark.parametrize("bulk", [False, True], ids=["one", "bulk"])
async def test_two_writers_each_adding_a_tag_keep_both(
    worker_db: async_sessionmaker[AsyncSession], bulk: bool
) -> None:
    """The second reads the check before the first commits, waits for its row, and
    adds its tag to what the first left."""
    async with worker_db() as seed:
        check_id = await _check(seed, await _agent(seed), tags=["a"])
        await seed.commit()

    async def add(db: AsyncSession, tag: str) -> None:
        if bulk:
            result = await CheckCoreService.bulk_modify(
                db,
                [check_id],
                CheckUpdate(),
                actor_is_admin=False,
                tag_edit=TagEdit(add=(tag,)),
            )
            assert result["success_count"] == 1, result
        else:
            await CheckCoreService.update_check(
                db, check_id, CheckUpdate(), tag_edit=TagEdit(add=(tag,))
            )

    async with worker_db() as first, worker_db() as second:
        await add(first, "b")
        waiting = asyncio.create_task(add(second, "c"))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await first.commit()
        await waiting
        await second.commit()

    async with worker_db() as db:
        assert await _tags(db, check_id) == ["a", "b", "c"]


# ── Counts ──────────────────────────────────────────────────────────────────


async def test_checks_are_counted_with_the_tags_they_carry(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    agent_id, other = await _agent(db), await _agent(db)
    up = await _check(db, agent_id, tags=["core", "eu"], display_name="up")
    await _check(db, agent_id, tags=["core", "core"], enabled=False)
    await _check(db, agent_id, tags=None, check_type="tcp")
    await _check(db, other, tags=["eu", "lab", "core"])
    db.add(make_check_result(check_id=up, agent_id=agent_id, success=True))
    await db.flush()

    async def count(**params: Any) -> dict[str, Any]:
        response = await client.get(f"{CHECKS}/count", params=params, headers=viewer)
        assert response.status_code == 200, response.text
        body: dict[str, Any] = api_body(response)
        page = await client.get(CHECKS, params=params, headers=viewer)
        assert body["total"] == api_body(page)["total"], params
        return body

    everything = await count()
    assert everything["total"] == 4
    assert everything["tags"] == [
        {"tag": "core", "count": 3},
        {"tag": "eu", "count": 2},
        {"tag": "lab", "count": 1},
    ]
    assert (await count(tag="eu"))["total"] == 2
    assert (await count(agent_id=str(other)))["tags"] == [
        {"tag": "core", "count": 1},
        {"tag": "eu", "count": 1},
        {"tag": "lab", "count": 1},
    ]
    assert await count(check_type="tcp") == {"total": 1, "tags": []}
    assert (await count(enabled_only=True))["total"] == 3
    assert (await count(status="up"))["total"] == 1
    assert (await count(status="unknown"))["total"] == 3
    assert (await count(search="up"))["total"] == 1
    assert await count(tag="none") == {"total": 0, "tags": []}
