"""The address the jobs of a group call: one key for all, and a name for each. The key
calls the heartbeats of its group and makes new ones, and does nothing else."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.heartbeat_group_key import group_key_digest, new_group_key
from app.core.heartbeat_token import new_heartbeat_token
from app.crud.heartbeat_group_crud import HeartbeatGroupCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.heartbeat_group_model import HeartbeatGroupMember
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from fixtures.envelope import api_body
from fixtures.heartbeat_groups import (
    EDITOR,
    make_group,
    read_group,
    the_jobs_machine,
)
from fixtures.heartbeats import DAY, HOUR, make_heartbeat
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest_asyncio.fixture
async def job() -> AsyncIterator[AsyncClient]:
    async with the_jobs_machine() as client:
        yield client


async def _outcomes(db: AsyncSession, group_id: UUID) -> dict[str, list[bool]]:
    """What is stored of each of the group's heartbeats, oldest first."""
    rows = await db.execute(
        select(HeartbeatGroupMember.called_as, CheckResult.success)
        .join(CheckResult, CheckResult.check_id == HeartbeatGroupMember.check_id)
        .where(HeartbeatGroupMember.group_id == group_id)
        .order_by(CheckResult.timestamp)
    )
    found: dict[str, list[bool]] = {}
    for name, success in rows:
        found.setdefault(name, []).append(success)
    return found


async def _checks(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(Check)) or 0


async def test_one_line_makes_and_calls_a_heartbeat_for_each_host(
    db: AsyncSession, job: AsyncClient
) -> None:
    group_id, path = await make_group(
        db, defaults={"period_seconds": HOUR, "grace_seconds": 120, "tags": ["backup"]}
    )

    first = await job.post(f"{path}/web07.example.com?create=1")
    again = await job.post(f"{path}/web07.example.com?create=1")
    other = await job.post(f"{path}/web08/fail?create=1", content=b"disk full")

    assert [api_body(r) for r in (first, again, other)] == [
        {"received": True, "created": True},
        {"received": True, "created": False},
        {"received": True, "created": True},
    ]
    assert first.headers["cache-control"] == "no-store"
    assert await _outcomes(db, group_id) == {
        "web07.example.com": [True, True],
        "web08": [False],
    }
    made = {
        beat.called_as: beat for beat in (await read_group(db, group_id)).heartbeats
    }
    check = await db.get(Check, made["web08"].check_id)
    assert check is not None
    assert (check.display_name, check.interval_seconds, check.tags) == (
        "web08",
        HOUR,
        ["backup"],
    )


async def test_what_the_call_says_beats_the_defaults_and_changes_none_made(
    db: AsyncSession, job: AsyncClient
) -> None:
    group_id, path = await make_group(
        db, defaults={"period_seconds": DAY, "tags": ["rack", "nas", "lab"]}
    )

    await job.post(f"{path}/a?create=1&period_seconds=3600&tags=nas,%20lab")
    await job.post(f"{path}/a?create=1&period_seconds=60")

    (beat,) = (await read_group(db, group_id)).heartbeats
    check = await db.get(Check, beat.check_id)
    assert check is not None
    assert (check.interval_seconds, check.tags) == (HOUR, ["nas", "lab"])


@pytest.mark.parametrize(
    "query",
    ["enabled=false", "display_name=x", "depends_on_check_id=x", "period_seconds=5"],
)
async def test_what_no_call_may_say_makes_nothing(
    db: AsyncSession, job: AsyncClient, query: str
) -> None:
    _, path = await make_group(db)

    refused = await job.post(f"{path}/a?create=1&{query}")

    assert refused.status_code == 422
    assert query.partition("=")[0] in refused.json()["message"]
    assert await _checks(db) == 0


@pytest.mark.parametrize(
    ("ending", "stored"),
    [("0", [True]), ("3", [False]), ("fail", [False]), ("start", []), ("log", [])],
)
async def test_an_ending_says_how_the_job_is(
    db: AsyncSession, job: AsyncClient, ending: str, stored: list[bool]
) -> None:
    group_id, path = await make_group(db)

    taken = await job.post(f"{path}/a/{ending}?create=1")

    assert taken.status_code == 200, taken.text
    assert (await _outcomes(db, group_id)).get("a", []) == stored
    assert (await read_group(db, group_id)).heartbeat_count == 1


@pytest.mark.parametrize(
    ("ending", "code"), [("256", 422), ("stop", 422), ("1/2", 404)]
)
async def test_an_ending_there_is_none_of_makes_nothing(
    db: AsyncSession, job: AsyncClient, ending: str, code: int
) -> None:
    _, path = await make_group(db)
    assert (await job.post(f"{path}/a/{ending}?create=1")).status_code == code
    assert await _checks(db) == 0


async def test_an_unknown_name_is_made_only_when_asked(
    db: AsyncSession, job: AsyncClient
) -> None:
    _, path = await make_group(db)

    refused = await job.post(f"{path}/a")

    assert refused.status_code == 404
    assert "?create=1" in refused.json()["message"]
    assert await _checks(db) == 0


@pytest.mark.parametrize("name", ["start", "fail", "log", "0", "255"])
async def test_an_ending_is_no_name(
    db: AsyncSession, job: AsyncClient, name: str
) -> None:
    _, path = await make_group(db)
    refused = await job.post(f"{path}/{name}?create=1")
    assert refused.status_code == 422
    assert "ending of the address" in refused.json()["message"]
    assert await _checks(db) == 0


@pytest.mark.parametrize("name", ["%00", "%E2%80%AEweb", "a" * 256, "%20"])
async def test_a_name_no_heartbeat_takes_is_refused(
    db: AsyncSession, job: AsyncClient, name: str
) -> None:
    _, path = await make_group(db)
    assert (await job.post(f"{path}/{name}?create=1")).status_code == 422
    assert await _checks(db) == 0


async def test_it_touches_nothing_outside_its_group(
    db: AsyncSession, job: AsyncClient
) -> None:
    alone, _ = await make_heartbeat(db, display_name="nightly")
    _, others = await make_group(db, "others")
    await job.post(f"{others}/web07?create=1")
    group_id, path = await make_group(db)

    for name in ("nightly", "web07"):
        without = await job.post(f"{path}/{name}/fail")
        refused = await job.post(f"{path}/{name}/fail?create=1")
        assert (without.status_code, refused.status_code) == (404, 409)
        assert "outside this group" in refused.json()["message"]

    assert (await read_group(db, group_id)).heartbeats == []
    results = await db.scalars(select(CheckResult.success))
    assert list(results) == [True]
    assert await db.get(Check, alone) is not None


async def test_the_group_fills_and_says_so(db: AsyncSession, job: AsyncClient) -> None:
    group_id, path = await make_group(db, max_heartbeats=2)

    codes = [(await job.post(f"{path}/web{n}?create=1")).status_code for n in range(3)]
    refused = await job.post(f"{path}/web3?create=1")

    assert codes == [200, 200, 409]
    assert refused.json()["error"] == "HEARTBEAT_GROUP_FULL"
    assert "holds 2 heartbeats, the most it may" in refused.json()["message"]
    # Those it has are called as before, and one deleted leaves room.
    assert (await job.post(f"{path}/web0")).status_code == 200
    (gone, _) = (await read_group(db, group_id)).heartbeats
    await CheckCoreService.delete_check(db, gone.check_id)
    assert (await job.post(f"{path}/web3?create=1")).status_code == 200


async def test_a_renamed_heartbeat_is_still_called(
    db: AsyncSession, job: AsyncClient
) -> None:
    group_id, path = await make_group(db)
    await job.post(f"{path}/web07?create=1")
    (beat,) = (await read_group(db, group_id)).heartbeats
    await HeartbeatCoreService.update(
        db, beat.check_id, HeartbeatUpdate(display_name="Backup of web07")
    )

    again = await job.post(f"{path}/web07?create=1")

    assert api_body(again)["created"] is False
    (same,) = (await read_group(db, group_id)).heartbeats
    assert (same.called_as, same.display_name) == ("web07", "Backup of web07")


async def test_a_key_replaced_or_revoked_lets_nothing_in(
    db: AsyncSession, job: AsyncClient
) -> None:
    group_id, old = await make_group(db)
    await job.post(f"{old}/a?create=1")

    new = (await HeartbeatGroupCoreService.replace_key(db, EDITOR, group_id)).ping_path
    refused = await job.post(f"{old}/a")
    taken = await job.post(f"{new}/a")
    revoked = await HeartbeatGroupCoreService.revoke_key(db, EDITOR, group_id)
    after = await job.post(f"{new}/a?create=1")

    assert (refused.status_code, taken.status_code, after.status_code) == (
        404,
        200,
        404,
    )
    assert (revoked.has_key, revoked.ping_path) == (False, None)
    assert await _outcomes(db, group_id) == {"a": [True, True]}


async def test_a_deleted_groups_heartbeats_stay_at_their_own_addresses(
    db: AsyncSession, job: AsyncClient
) -> None:
    group_id, path = await make_group(db)
    await job.post(f"{path}/a?create=1")
    (beat,) = (await read_group(db, group_id)).heartbeats

    kept = await HeartbeatGroupCoreService.delete_group(db, group_id)

    assert kept == 1
    assert (await job.post(f"{path}/a?create=1")).status_code == 404
    _, heartbeat = await HeartbeatCoreService._held_to_write(db, beat.check_id)
    own = await job.post(f"/api/v1/ping/{heartbeat.token}")
    assert own.status_code == 200


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_a_link_preview_makes_nothing(
    db: AsyncSession, job: AsyncClient, method: str
) -> None:
    _, path = await make_group(db)
    for ending in ("", "/fail", "/0"):
        answer = await job.request(method, f"{path}/a{ending}?create=1")
        assert answer.status_code == 405
    assert await _checks(db) == 0


async def test_a_heartbeats_own_address_is_no_groups_and_the_other_way(
    db: AsyncSession, job: AsyncClient
) -> None:
    """`<token>/fail` and `<key>/<name>` have one shape: the prefix tells them apart."""
    check_id, token = await make_heartbeat(db)
    assert (await job.post(f"/api/v1/ping/{token}/fail")).status_code == 200
    for wrong in (f"{token}/web07?create=1", f"{new_heartbeat_token()}/fail"):
        assert (await job.post(f"/api/v1/ping/{wrong}")).status_code in (404, 422)
    assert await _checks(db) == 1
    assert await db.get(Check, check_id) is not None


async def test_wrong_keys_are_counted_by_client_and_right_ones_are_not(
    db: AsyncSession, job: AsyncClient
) -> None:
    _, path = await make_group(db)
    bodies = set()
    codes = []
    wrong_ones = [path[:-1], "/api/v1/ping/luxswirl_hg_x"]
    for wrong in wrong_ones + [
        f"/api/v1/ping/{new_group_key()}" for _ in range(rate_limit.PING_GUESSES - 1)
    ]:
        answer = await job.post(f"{wrong}/a?create=1")
        codes.append(answer.status_code)
        bodies.add(answer.json()["message"])
        assert wrong.rpartition("/")[2] not in answer.text

    assert codes == [404] * rate_limit.PING_GUESSES + [429]
    assert bodies == {"No heartbeat group has this key", "Called too often"}
    assert (await job.post(f"{path}/a?create=1")).status_code == 200


async def test_one_job_gone_wild_keeps_no_other_from_being_heard(
    db: AsyncSession, job: AsyncClient
) -> None:
    _, path = await make_group(db)

    codes = [
        (await job.post(f"{path}/wild?create=1")).status_code
        for _ in range(rate_limit.PING_CALLS + 1)
    ]

    assert (codes[-2], codes[-1]) == (200, 429)
    assert (await job.post(f"{path}/calm?create=1")).status_code == 200


async def test_a_key_has_a_limit_of_its_own_over_every_name(
    db: AsyncSession, job: AsyncClient
) -> None:
    _, path = await make_group(db)
    _, others = await make_group(db, "others")
    digest = group_key_digest(path.rpartition("/")[2])
    for n in range(rate_limit.PING_GROUP_CALLS):
        assert rate_limit.count_group_ping(digest, f"web{n}") is None

    assert (await job.post(f"{path}/a?create=1")).status_code == 429
    assert (await job.post(f"{others}/a?create=1")).status_code == 200


async def _at_once(calls: list[str]) -> list[int]:
    async def one(path: str) -> int:
        async with the_jobs_machine() as client:
            return (await client.post(path)).status_code

    return list(await asyncio.gather(*(one(path) for path in calls)))


async def test_first_calls_at_once_make_one_heartbeat_and_none_past_the_limit(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On sessions of their own: each finds no heartbeat of the name, and then waits
    until every other has found none too."""
    async with worker_db() as db:
        group_id, path = await make_group(db, max_heartbeats=2)
        await db.commit()
    asked = ("a", "a", "a", "b", "c")
    calls = [f"{path}/{name}?create=1" for name in asked]
    looked, original = 0, HeartbeatGroupCRUD.called

    async def called(*args: Any) -> Any:
        nonlocal looked
        found = await original(*args)
        looked += 1
        for _ in range(100):
            if looked >= len(calls):
                break
            await asyncio.sleep(0.02)
        return found

    monkeypatch.setattr(HeartbeatGroupCRUD, "called", staticmethod(called))

    codes = await _at_once(calls)

    # Two names have room; every call of a name that was refused was refused whole.
    async with worker_db() as db:
        held = (await read_group(db, group_id)).heartbeats
        outcomes = await _outcomes(db, group_id)
    assert len(held) == 2, codes
    names = list(asked)
    for name, code in zip(names, codes, strict=True):
        assert code == (200 if name in outcomes else 409)
    assert {name: len(found) for name, found in outcomes.items()} == {
        name: names.count(name) for name in outcomes
    }
