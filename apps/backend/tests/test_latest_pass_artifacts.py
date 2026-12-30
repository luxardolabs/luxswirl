"""A check's screenshots and traces are kept for every failed run, and of its passing
runs for the newest alone, whatever its agents send and in whatever order.

Each upload here is an agent's own, over the API it uses, with its own key.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import time
from collections.abc import AsyncIterator, Collection
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException, CheckNotFoundException
from app.core.rate_limit import limiter
from app.crud.artifact_crud import ArtifactCRUD
from app.crud.check_crud import CheckCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.check_artifact_model import CheckArtifact
from app.models.check_model import Check
from app.models.enum_model import CheckArtifactType
from app.models.latest_pass_artifact_model import LatestPassArtifact
from app.schemas.check_artifact_schema import CheckArtifactCreate
from app.services.core import artifact_core_service
from app.services.core.artifact_core_service import ArtifactCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.cleanup_core_service import cleanup_check_artifacts
from app.services.core.timescale_core_service import TimescaleCoreService
from fixtures.check_runs import KEY, add_agent
from fixtures.envelope import api_body
from fixtures.factories import make_check, make_check_result, make_user
from fixtures.mcp_wire import user_with_token
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BOTH = ("screenshot", "trace")
_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/044_latest_pass_artifacts.py"
)


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def _check(db: AsyncSession, **fields: Any) -> tuple[Agent, Check]:
    agent = await add_agent(db)
    check = make_check(agent_id=agent.id, check_type="synthetic", **fields)
    db.add(check)
    await db.flush()
    return agent, check


async def _result(
    db: AsyncSession,
    check_id: UUID,
    agent_id: UUID,
    run: UUID,
    at: datetime,
    *,
    passed: bool,
) -> None:
    row = make_check_result(
        check_id=check_id,
        agent_id=agent_id,
        timestamp=at,
        success=passed,
        error=None if passed else "Synthetic check failed",
        metrics=json.dumps({"synthetic": {"status": "success", "steps": []}}),
    )
    row.id = run
    db.add(row)
    await db.flush()


async def _upload(
    client: AsyncClient,
    check_id: UUID,
    agent_id: UUID,
    run: UUID,
    at: datetime,
    kinds: Collection[str] = BOTH,
) -> list[UUID]:
    """The run's artifacts, sent as an agent sends them; the ids answered."""
    ids = []
    for kind in kinds:
        answered = await client.post(
            "/api/v1/agent/artifacts",
            json={
                "agent_id": str(agent_id),
                "check_id": str(check_id),
                "check_result_id": str(run),
                "check_result_timestamp": at.isoformat(),
                "artifact_type": kind,
                "content_type": "image/png"
                if kind == "screenshot"
                else "application/zip",
                "filename": f"{run}.{kind}",
                "data_base64": base64.b64encode(run.bytes).decode(),
            },
            headers={"Authorization": f"Bearer {KEY}"},
        )
        assert answered.status_code == 201, answered.text
        ids.append(UUID(api_body(answered)["id"]))
    return ids


async def _run(
    client: AsyncClient,
    db: AsyncSession,
    check: Check,
    agent: Agent,
    minutes_ago: float,
    *,
    passed: bool,
) -> UUID:
    """A run of the check: its result stored, then its artifacts sent."""
    run, at = uuid4(), utc_now() - timedelta(minutes=minutes_ago)
    await _result(db, check.id, agent.id, run, at, passed=passed)
    await _upload(client, check.id, agent.id, run, at)
    return run


async def _kept(db: AsyncSession, check_id: UUID) -> dict[UUID, int]:
    """The check's runs that have artifacts, and how many each."""
    kept: dict[UUID, int] = {}
    for model in (CheckArtifact, LatestPassArtifact):
        rows = await db.execute(
            select(model.check_result_id, func.count())
            .where(model.check_id == check_id)
            .group_by(model.check_result_id)
        )
        for run, held in rows:
            kept[run] = kept.get(run, 0) + held
    return kept


async def test_every_failed_run_and_the_newest_passing_one_keep_theirs(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, check = await _check(db)
    other = make_check(agent_id=agent.id, check_type="synthetic")
    db.add(other)
    await db.flush()
    others = await _run(client, db, other, agent, 50, passed=True)
    runs = [
        (await _run(client, db, check, agent, 40 - n, passed=passed), passed)
        for n, passed in enumerate([True, False, True, True, False, True, False])
    ]

    failed = [run for run, passed in runs if not passed]
    newest = [run for run, passed in runs if passed][-1]
    assert await _kept(db, check.id) == dict.fromkeys([*failed, newest], 2)
    assert await _kept(db, other.id) == {others: 2}


async def test_what_was_stored_before_is_left_to_the_retention(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, check = await _check(db)
    stored = []
    for days in (2, 1):
        run, at = uuid4(), utc_now() - timedelta(days=days)
        await _result(db, check.id, agent.id, run, at, passed=True)
        db.add(
            CheckArtifact(
                check_id=check.id,
                check_result_id=run,
                check_result_timestamp=at,
                artifact_type=CheckArtifactType.TRACE,
                content_type="application/zip",
                filename="t.zip",
                size_bytes=1,
                data=b"x",
                created_at=at,
            )
        )
        stored.append(run)
    await db.flush()

    first = await _run(client, db, check, agent, 5, passed=True)
    second = await _run(client, db, check, agent, 1, passed=True)

    assert await _kept(db, check.id) == {**dict.fromkeys(stored, 1), second: 2}
    assert first not in stored


async def test_a_run_told_of_late_takes_no_newer_ones_place(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Two agents of one replicate check, the second one's upload behind."""
    one, check = await _check(
        db, assignment_mode="replicate", agent_selector={"tags": ["edge"]}
    )
    one.tags = ["edge"]
    two = await add_agent(db, tags=["edge"])
    newest = await _run(client, db, check, one, 1, passed=True)

    late, at = uuid4(), utc_now() - timedelta(minutes=2)
    await _result(db, check.id, two.id, late, at, passed=True)
    (answered,) = await _upload(client, check.id, two.id, late, at, ["trace"])
    failed = await _run(client, db, check, two, 3, passed=False)

    assert await _kept(db, check.id) == {newest: 2, failed: 2}
    assert await ArtifactCRUD.get_by_id(db, answered) is None

    after = await _run(client, db, check, two, 0, passed=True)
    assert await _kept(db, check.id) == {after: 2, failed: 2}


async def test_a_run_whose_result_comes_later_is_settled_then(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The report failed and its results wait on the agent's disk, but the artifacts
    came through: nothing is lost until the results say how the runs ended."""
    agent, check = await _check(db)
    told = await _run(client, db, check, agent, 30, passed=True)
    now = utc_now()
    waiting = [(uuid4(), now - timedelta(minutes=20 - n), n != 1) for n in range(3)]
    for run, at, _ in waiting:
        await _upload(client, check.id, agent.id, run, at)
    assert await _kept(db, check.id) == {
        told: 2,
        **{run: 2 for run, _, _ in waiting},
    }

    for run, at, passed in waiting:
        await _result(db, check.id, agent.id, run, at, passed=passed)
    newest = await _run(client, db, check, agent, 1, passed=True)

    assert await _kept(db, check.id) == {waiting[1][0]: 2, newest: 2}


async def test_a_failure_settles_nothing_away_that_it_should_not(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The newest passing run stays for a failure to be compared with, through a move
    of the check to another agent too."""
    agent, check = await _check(db)
    passed = await _run(client, db, check, agent, 9, passed=True)
    elsewhere = await add_agent(db)
    check.agent_id = elsewhere.id
    await db.flush()
    failed = [
        await _run(client, db, check, elsewhere, 5 - n, passed=False) for n in range(3)
    ]
    assert await _kept(db, check.id) == dict.fromkeys([passed, *failed], 2)


@pytest.mark.parametrize("next_passes", [True, False])
async def test_the_next_run_settles_them_however_it_ends(
    client: AsyncClient, db: AsyncSession, next_passes: bool
) -> None:
    agent, check = await _check(db)
    now = utc_now()
    waiting = [(uuid4(), now - timedelta(minutes=20 - n)) for n in range(4)]
    for run, at in waiting:
        await _upload(client, check.id, agent.id, run, at)
        await _result(db, check.id, agent.id, run, at, passed=True)
    following = await _run(client, db, check, agent, 1, passed=next_passes)
    kept = [following] if next_passes else [waiting[-1][0], following]
    assert await _kept(db, check.id) == dict.fromkeys(kept, 2)


async def test_a_late_run_leaves_nothing_of_what_it_sent_before(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Its screenshot came before its result, and its trace after a newer run passed."""
    agent, check = await _check(db)
    late, at = uuid4(), utc_now() - timedelta(minutes=5)
    await _upload(client, check.id, agent.id, late, at, ["screenshot"])
    newest = await _run(client, db, check, agent, 1, passed=True)
    await _result(db, check.id, agent.id, late, at, passed=True)
    await _upload(client, check.id, agent.id, late, at, ["trace"])
    assert await _kept(db, check.id) == {newest: 2}


@pytest.mark.parametrize(
    ("stamp", "status"),
    [
        ("2026-12-01T10:00:00", 201),
        ("0001-01-01T00:00:00+00:00", 422),
        ("9999-12-31T23:59:59.999999+00:00", 422),
    ],
)
async def test_an_odd_stamp_is_answered_and_never_an_error(
    client: AsyncClient, db: AsyncSession, stamp: str, status: int
) -> None:
    agent, check = await _check(db)
    answered = await client.post(
        "/api/v1/agent/artifacts",
        json={
            "agent_id": str(agent.id),
            "check_id": str(check.id),
            "check_result_id": str(uuid4()),
            "check_result_timestamp": stamp,
            "artifact_type": "trace",
            "content_type": "application/zip",
            "filename": "t.zip",
            "data_base64": "eA==",
        },
        headers={"Authorization": f"Bearer {KEY}"},
    )
    assert answered.status_code == status, answered.text


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize("deleted", [True, False])
async def test_an_upload_beside_a_delete_of_its_check_is_answered_in_time(
    worker_db: Any, client: AsyncClient, passed: bool, deleted: bool
) -> None:
    run, at = uuid4(), utc_now()
    async with worker_db() as s:
        agent, check = await _check(s)
        await _result(s, check.id, agent.id, run, at, passed=passed)
        await s.commit()
        check_id, agent_id = check.id, agent.id
    body = CheckArtifactCreate(
        agent_id=agent_id,
        check_id=check_id,
        check_result_id=run,
        check_result_timestamp=at,
        artifact_type="trace",
        content_type="application/zip",
        filename="t.zip",
        data_base64="eA==",
    )

    async def upload() -> type[Exception] | None:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL statement_timeout = '2s'"))
            try:
                await ArtifactCoreService.create_artifact(
                    s, agent_id, body, verified_key_hash=None
                )
            except Exception as exc:  # what it is, is what the test asserts
                return type(exc)
            finally:
                await s.rollback()
        return None

    async with worker_db() as deleting:
        await CheckCRUD.lock_for_delete(deleting, check_ids=[check_id])
        asked = asyncio.create_task(upload())
        if deleted:
            await asyncio.sleep(0.5)
            await deleting.execute(delete(Check).where(Check.id == check_id))
            await deleting.commit()
        told = await asked
        await deleting.rollback()
    assert told is (CheckNotFoundException if deleted else CheckBusyException)


@pytest.mark.parametrize("first", ["the delete", "the cleanup"])
async def test_the_cleanup_and_a_delete_of_a_check_never_cross(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """The check has expired rows in both tables, and is deleted while the cleanup
    runs: before or after it has emptied `check_artifacts`."""
    long_ago = utc_now() - timedelta(days=60)
    async with worker_db() as s:
        agent, check = await _check(s)
        for model, sender in (
            (CheckArtifact, {}),
            (LatestPassArtifact, {"agent_id": agent.id}),
        ):
            s.add(
                model(
                    **sender,
                    check_id=check.id,
                    check_result_id=uuid4(),
                    check_result_timestamp=long_ago,
                    artifact_type=CheckArtifactType.TRACE,
                    content_type="application/zip",
                    filename="t.zip",
                    size_bytes=1,
                    data=b"x",
                    created_at=long_ago,
                )
            )
        await s.commit()
        check_id = check.id

    reached = asyncio.Event()
    emptied = ArtifactCRUD.delete_failed_runs_older_than

    async def slowly(db: AsyncSession, cutoff: datetime) -> int:
        if first == "the delete":
            reached.set()
            await asyncio.sleep(1)
        gone = await emptied(db, cutoff)
        if first == "the cleanup":
            reached.set()
            await asyncio.sleep(1)
        return gone

    monkeypatch.setattr(ArtifactCRUD, "delete_failed_runs_older_than", slowly)
    cleaning = asyncio.create_task(cleanup_check_artifacts())
    await asyncio.wait_for(reached.wait(), 5)
    async with worker_db() as s:
        # What a delete of a check does, in its order.
        await CheckCRUD.lock_for_delete(s, check_ids=[check_id])
        await s.execute(delete(CheckArtifact).where(CheckArtifact.check_id == check_id))
        await s.execute(delete(Check).where(Check.id == check_id))
        await s.commit()
    await cleaning
    async with worker_db() as s:
        assert await _kept(s, check_id) == {}


async def test_one_stamped_too_far_ahead_for_its_result_is_not_stored(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, check = await _check(db)
    await _upload(client, check.id, agent.id, uuid4(), utc_now() + timedelta(minutes=9))
    assert await _kept(db, check.id) == {}


async def test_two_uploads_at_once_leave_one_passing_run(
    worker_db: Any, client: AsyncClient
) -> None:
    now = utc_now()
    runs = [(uuid4(), now - timedelta(seconds=n)) for n in range(6)]
    async with worker_db() as s:
        agent, check = await _check(s)
        for run, at in runs:
            await _result(s, check.id, agent.id, run, at, passed=True)
        await s.commit()
        check_id, agent_id = check.id, agent.id

    await asyncio.gather(
        *(_upload(client, check_id, agent_id, run, at, ["trace"]) for run, at in runs)
    )
    async with worker_db() as s:
        assert await _kept(s, check_id) == {runs[0][0]: 1}


async def test_a_failed_runs_upload_is_stored_beside_one_that_hangs(
    worker_db: Any, client: AsyncClient
) -> None:
    """Another agent's upload for the check has replaced the newest run and never ends:
    this one stops waiting for it, and touches nothing it holds."""
    async with worker_db() as s:
        agent, check = await _check(s)
        for minutes in (9, 5):
            run, at = uuid4(), utc_now() - timedelta(minutes=minutes)
            await _result(s, check.id, agent.id, run, at, passed=True)
            s.add(
                LatestPassArtifact(
                    check_id=check.id,
                    agent_id=agent.id,
                    check_result_id=run,
                    check_result_timestamp=at,
                    run_passed=True,
                    artifact_type=CheckArtifactType.TRACE,
                    content_type="application/zip",
                    filename="t.zip",
                    size_bytes=1,
                    data=b"x",
                )
            )
        failed, now = uuid4(), utc_now()
        await _result(s, check.id, agent.id, failed, now, passed=False)
        await s.commit()
        check_id, agent_id = check.id, agent.id
    async with worker_db() as hanging:
        assert await ArtifactCRUD.hold_latest_pass(hanging, check_id)
        await hanging.execute(
            delete(LatestPassArtifact).where(LatestPassArtifact.check_id == check_id)
        )
        await _upload(client, check_id, agent_id, failed, now, ["trace"])
        await hanging.rollback()
    async with worker_db() as s:
        assert (await _kept(s, check_id))[failed] == 1


async def _planted(
    db: AsyncSession, check_id: UUID, agent_id: UUID, many: int, minutes_ago: float = 5
) -> None:
    """`many` one-byte artifacts of an agent, each naming a run it never reports."""
    # `MAX_UNDECIDED` keeps an agent from reaching these numbers over the API.
    columns = [column.name for column in inspect(LatestPassArtifact).columns]
    given = {
        "id": "gen_random_uuid()",
        "check_id": ":check",
        "agent_id": ":agent",
        "check_result_id": "gen_random_uuid()",
        "check_result_timestamp": ":at",
        "run_passed": "NULL",
        "artifact_type": "'trace'",
        "content_type": "'application/zip'",
        "filename": "'t.zip'",
        "size_bytes": "1",
        "data": "'x'",
        "created_at": ":at",
    }
    named = [name for name in given if name in columns]
    await db.execute(
        text(
            f"INSERT INTO latest_pass_artifacts ({', '.join(named)})"
            f" SELECT {', '.join(given[name] for name in named)}"
            " FROM generate_series(1, CAST(:many AS int))"
        ),
        {
            "check": check_id,
            "many": many,
            "at": utc_now() - timedelta(minutes=minutes_ago),
        }
        | ({"agent": agent_id} if "agent_id" in columns else {}),
    )


async def _two_agents(db: AsyncSession) -> tuple[Agent, Agent, Check]:
    """A replicate check and the two agents that run it."""
    one, check = await _check(
        db, assignment_mode="replicate", agent_selector={"tags": ["edge"]}
    )
    one.tags = ["edge"]
    return one, await add_agent(db, tags=["edge"]), check


@pytest.mark.parametrize("many", [1_000, 33_000])
async def test_a_failed_run_is_stored_beside_a_siblings_flood(
    client: AsyncClient, db: AsyncSession, many: int
) -> None:
    flooding, sibling, check = await _two_agents(db)
    await _planted(db, check.id, flooding.id, many)
    failed = await _run(client, db, check, sibling, 1, passed=False)
    assert (await _kept(db, check.id))[failed] == 2


async def test_a_siblings_flood_slows_no_upload(
    worker_db: Any, client: AsyncClient
) -> None:
    """Ten failed runs' uploads at once take about as long beside 30,000 undecided
    artifacts of another agent as beside none: in one of three tries, since what a
    flood costs is there in each, and what a busy machine costs is not."""

    async def seconds_beside(many: int) -> float:
        async with worker_db() as s:
            flooding, sibling, check = await _two_agents(s)
            await _planted(s, check.id, flooding.id, many)
            runs = [(uuid4(), utc_now() - timedelta(seconds=n)) for n in range(10)]
            for run, at in runs:
                await _result(s, check.id, sibling.id, run, at, passed=False)
            await s.commit()
            check_id, agent_id = check.id, sibling.id
        began = time.monotonic()
        await asyncio.gather(
            *(
                _upload(client, check_id, agent_id, run, at, ["trace"])
                for run, at in runs
            )
        )
        return time.monotonic() - began

    took: list[tuple[float, float]] = []
    while len(took) < 3 and not any(flood < none + 1.5 for none, flood in took):
        took.append((await seconds_beside(0), await seconds_beside(30_000)))
    assert any(flood < none + 1.5 for none, flood in took), took


async def test_an_agents_undecided_ones_are_bounded_for_it_alone(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its own oldest go; a sibling's stay, and so does its own failed run."""
    monkeypatch.setattr(artifact_core_service, "MAX_UNDECIDED", 4, raising=False)
    flooding, sibling, check = await _two_agents(db)
    now = utc_now()
    waiting = uuid4()
    await _upload(client, check.id, sibling.id, waiting, now - timedelta(minutes=30))
    failed = await _run(client, db, check, flooding, 20, passed=False)
    await _planted(db, check.id, flooding.id, 9, minutes_ago=10)
    sent = [uuid4() for _ in range(2)]
    for run in sent:
        await _upload(client, check.id, flooding.id, run, now)
    held = await _kept(db, check.id)
    assert held == {waiting: 2, failed: 2, **dict.fromkeys(sent, 2)}

    owners = await db.scalars(
        select(LatestPassArtifact.agent_id)
        .where(LatestPassArtifact.check_id == check.id)
        .distinct()
    )
    assert set(owners) == {flooding.id, sibling.id}


async def test_a_report_never_waits_for_an_upload(
    worker_db: Any, client: AsyncClient
) -> None:
    """An upload that has replaced the newest run and not committed holds up no result
    of the same check."""
    async with worker_db() as s:
        agent, check = await _check(s)
        await s.commit()
        check_id, agent_id, name = check.id, agent.id, check.display_name
    async with worker_db() as uploading:
        assert await ArtifactCRUD.hold_latest_pass(uploading, check_id)
        await uploading.execute(
            delete(LatestPassArtifact).where(LatestPassArtifact.check_id == check_id)
        )
        reported = await asyncio.wait_for(
            client.post(
                "/api/v1/agent/reports",
                json={
                    "agent_id": str(agent_id),
                    "checks": [
                        {
                            "check_id": str(check_id),
                            "result_id": str(uuid4()),
                            "display_name": name,
                            "check_type": "synthetic",
                            "target": "https://example.com",
                            "success": True,
                            "latency_ms": 5.0,
                            "timestamp": utc_now().isoformat(),
                        }
                    ],
                },
                headers={"Authorization": f"Bearer {KEY}"},
            ),
            2,
        )
        assert reported.status_code == 202, reported.text
        assert api_body(reported)["results_failed"] == 0
        await uploading.rollback()


async def test_the_retention_covers_the_newest_passing_run_too(
    worker_db: Any, client: AsyncClient
) -> None:
    async with worker_db() as s:
        agent, check = await _check(s)
        for days, passed in ((40, True), (1, None)):
            s.add(
                LatestPassArtifact(
                    check_id=check.id,
                    agent_id=agent.id,
                    check_result_id=uuid4(),
                    check_result_timestamp=utc_now() - timedelta(days=days),
                    run_passed=passed,
                    artifact_type=CheckArtifactType.TRACE,
                    content_type="application/zip",
                    filename="t.zip",
                    size_bytes=1,
                    data=b"x",
                    created_at=utc_now() - timedelta(days=days),
                )
            )
        await s.commit()
        check_id = check.id
    assert (await cleanup_check_artifacts())["deleted"] == 1
    async with worker_db() as s:
        assert len(await _kept(s, check_id)) == 1
        await CheckCoreService.delete_check(s, check_id, actor_is_admin=True)
        await s.commit()
    async with worker_db() as s:
        assert await _kept(s, check_id) == {}


# ── A release back and forward again ─────────────────────────────────────────


async def _migrate(db: AsyncSession, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(session: Any) -> None:
        with Operations.context(MigrationContext.configure(session.connection())):
            getattr(module, step)()

    await db.run_sync(run)


async def test_a_downgrade_leaves_the_release_before_every_recording(
    client: AsyncClient, db: AsyncSession
) -> None:
    """The newest passing run's, and those of a run that turned out to have failed,
    are where that release reads them, one older than the compression too."""
    agent, check = await _check(db)
    late, at = uuid4(), utc_now() - timedelta(days=10)
    await _upload(client, check.id, agent.id, late, at)
    await db.execute(
        text("UPDATE latest_pass_artifacts SET created_at = :at"), {"at": at}
    )
    db.add(
        CheckArtifact(
            check_id=check.id,
            check_result_id=(old := uuid4()),
            check_result_timestamp=at,
            artifact_type=CheckArtifactType.TRACE,
            content_type="application/zip",
            filename="t.zip",
            size_bytes=1,
            data=b"x",
            created_at=at,
        )
    )
    await db.flush()
    await db.execute(
        text("SELECT compress_chunk(c) FROM show_chunks('check_artifacts') c")
    )
    passed = await _run(client, db, check, agent, 1, passed=True)

    await _migrate(db, "downgrade")
    held = await db.execute(
        select(CheckArtifact.check_result_id, CheckArtifact.data).where(
            CheckArtifact.check_id == check.id
        )
    )
    assert sorted((run, data) for run, data in held) == sorted(
        [(old, b"x"), *[(run, run.bytes) for run in (late, passed) for _ in BOTH]]
    )
    assert not await db.run_sync(
        lambda s: inspect(s.connection()).has_table("latest_pass_artifacts")
    )

    await _migrate(db, "upgrade")
    newest = await _run(client, db, check, agent, 0, passed=True)
    assert await _kept(db, check.id) == {old: 1, late: 2, passed: 2, newest: 2}


async def test_database_health_counts_the_table(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, check = await _check(db)
    await _run(client, db, check, agent, 1, passed=True)
    await db.execute(text("ANALYZE latest_pass_artifacts"))
    counted = (await TimescaleCoreService.get_table_row_counts(db))[
        "latest_pass_artifacts"
    ]
    assert counted["row_count"] == 2
    assert counted["size_bytes"] > 0


# ── What a reader of a run with none is told ─────────────────────────────────


async def _panel(client: AsyncClient, check: Check, run: UUID) -> Response:
    return await client.get(f"/check/{check.id}", params={"result_id": str(run)})


async def test_a_run_whose_recordings_went_says_so_wherever_it_is_read(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, check = await _check(db)
    run, at = uuid4(), utc_now() - timedelta(minutes=9)
    await _result(db, check.id, agent.id, run, at, passed=True)
    gone = await _upload(client, check.id, agent.id, run, at)
    newest = await _run(client, db, check, agent, 1, passed=True)
    listed = await CheckResultCoreService.get_artifacts_for_result(
        db, check.id, newest, utc_now()
    )
    assert {artifact.artifact_type for artifact in listed} == set(BOTH)

    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    client.cookies.set(settings.security.session_cookie_name, session)

    shown = await _panel(client, check, run)
    assert shown.status_code == 200
    assert "No screenshot or trace is kept for this run." in shown.text
    assert "/artifacts/" not in shown.text
    current = await _panel(client, check, newest)
    assert "No screenshot or trace is kept" not in current.text
    assert current.text.count("data-image-modal") == 1

    for artifact in gone:
        for page in ("view", "viewer"):
            answer = await client.get(f"/artifacts/{artifact}/{page}")
            assert answer.status_code == 404
            assert "no longer kept" in answer.text

    _, token = await user_with_token(db, "editor", ["*"])
    headers = {"Authorization": f"Bearer {token}"}
    base = f"/api/v1/admin/checks/{check.id}/results/{run}"
    result = await client.get(base, headers=headers)
    assert (result.status_code, api_body(result)["artifacts"]) == (200, [])
    answer = await client.get(f"{base}/artifacts/{gone[0]}", headers=headers)
    assert answer.status_code == 404
    assert "no longer kept" in answer.json()["message"]


async def test_a_viewer_is_told_nothing_of_what_is_kept(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, check = await _check(db)
    run = await _run(client, db, check, agent, 1, passed=True)
    user = make_user(role="viewer")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    client.cookies.set(settings.security.session_cookie_name, session)
    shown = await _panel(client, check, run)
    assert "/artifacts/" not in shown.text
    assert "No screenshot or trace" not in shown.text
