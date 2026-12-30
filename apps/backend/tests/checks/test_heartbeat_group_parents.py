"""What a group's new heartbeats depend on: judged as it is set, and never a reason for a
job's first call to fail."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from app.core.exceptions import (
    CheckBusyException,
    HeartbeatBusyException,
    ValidationException,
)
from app.core.heartbeat_call import HeartbeatCall
from app.models.check_model import Check
from app.models.enum_model import HeartbeatCallKind
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from fixtures.factories import make_agent, make_check
from fixtures.heartbeat_groups import make_group, read_group, the_jobs_machine
from fixtures.heartbeats import DAY, make_heartbeat
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _router(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="router")
    db.add(check)
    await db.flush()
    return check.id


async def _group_under(db: AsyncSession, parent: UUID) -> tuple[UUID, str]:
    return await make_group(
        db, defaults={"period_seconds": DAY, "depends_on_check_id": str(parent)}
    )


async def _parent_of(db: AsyncSession, group_id: UUID) -> UUID | None:
    (beat,) = (await read_group(db, group_id)).heartbeats
    check = await db.get(Check, beat.check_id, populate_existing=True)
    assert check is not None
    return check.depends_on_check_id


async def test_a_new_heartbeat_depends_on_the_groups_check(db: AsyncSession) -> None:
    router = await _router(db)
    group_id, path = await _group_under(db, router)
    async with the_jobs_machine() as http:
        assert (await http.post(f"{path}/a?create=1")).status_code == 200
    assert await _parent_of(db, group_id) == router


async def test_a_deleted_check_fails_no_first_call_and_the_page_says_so(
    db: AsyncSession,
) -> None:
    router = await _router(db)
    group_id, path = await _group_under(db, router)
    assert not (await read_group(db, group_id)).parent_deleted
    await CheckCoreService.delete_check(db, router)

    async with the_jobs_machine() as http:
        made = await http.post(f"{path}/a?create=1")
    async with web_client_as(db, "editor") as client:
        panel = await client.get(f"/heartbeat-groups/{group_id}")

    assert made.status_code == 200, made.text
    assert await _parent_of(db, group_id) is None
    group = await read_group(db, group_id)
    assert (group.parent_deleted, group.defaults.depends_on_check_id) == (True, None)
    assert "depend on was deleted" in panel.text


async def test_a_link_that_is_refused_fails_no_first_call(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chain above the check may have grown since to the longest there may be."""
    group_id, path = await _group_under(db, await _router(db))

    async def link(*_: object) -> None:
        raise ValidationException("the chain is too long")

    monkeypatch.setattr(CheckDependencyCoreService, "link", staticmethod(link))
    async with the_jobs_machine() as http:
        assert (await http.post(f"{path}/a?create=1")).status_code == 200
    assert await _parent_of(db, group_id) is None


async def test_a_busy_check_has_the_call_sent_again(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`curl --retry` sends a 503 again, and gives a 409 up."""
    group_id, path = await _group_under(db, await _router(db))

    async def hold(*_: object) -> None:
        raise CheckBusyException()

    monkeypatch.setattr(CheckDependencyCoreService, "hold", staticmethod(hold))
    with pytest.raises(HeartbeatBusyException) as busy:
        await HeartbeatGroupCoreService.take_call(
            db,
            path.rpartition("/")[2],
            "a",
            HeartbeatCall(kind=HeartbeatCallKind.SUCCESS),
            create=True,
            said={},
        )
    assert busy.value.status_code == 503
    assert (await read_group(db, group_id)).heartbeats == []


async def test_what_nothing_can_depend_on_is_refused_as_it_is_set(
    db: AsyncSession,
) -> None:
    heartbeat, _ = await make_heartbeat(db)
    for parent in (heartbeat, uuid4()):
        with pytest.raises(ValidationException, match="cannot depend on"):
            await _group_under(db, parent)


async def test_the_form_sets_and_clears_it(db: AsyncSession) -> None:
    router = await _router(db)
    group_id, _ = await make_group(db)
    form = {
        "name": "backups",
        "max_heartbeats": "10",
        "period": "1",
        "period_unit": "days",
        "grace": "1",
        "grace_unit": "hours",
    }
    seen = []
    async with web_client_as(db, "editor") as client:
        for chosen in (str(router), ""):
            saved = await client.post(
                f"/heartbeat-groups/{group_id}",
                data=form | {"depends_on_check_id": chosen},
            )
            assert saved.status_code == 200, saved.text
            seen.append((await read_group(db, group_id)).defaults.depends_on_check_id)
    assert seen == [router, None]
