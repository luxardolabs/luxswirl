"""A check judged by several statuses beside agents that cannot judge them, odd
stored lists, and what an operator types.

An agent that cannot judge a check takes it from no agent that can, and holds no
outage open; and it stands in the way of no edit that leaves the statuses alone."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_outage_core_service import CheckOutageCoreService
from checks import test_accepted_statuses as base
from checks.test_check_forms_save_what_they_show import _posted, _signed_in
from fixtures.envelope import api_body
from fixtures.factories import make_check, make_check_result
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new, old = base.api, base.new, base.old
CHECKS, SEVERAL, URL = base.CHECKS, base.SEVERAL, base.URL
LIST = {"accepted_statuses": SEVERAL}


async def _served(db: AsyncSession, agent: Agent) -> set[UUID]:
    """What the agent is served when it names what its row says it can do."""
    answer = await CheckApiCoreService.check_list_for_agent(
        db,
        agent.id,
        verified_key_hash=agent.api_key_hash,
        features=agent.features or (),
    )
    return {c.id for c in answer.checks}


async def _placed(
    db: AsyncSession, agent: Agent, mode: str, count: int = 1
) -> list[Check]:
    made = []
    for n in range(count):
        check = make_check(
            agent_id=agent.id,
            display_name=f"placed-{n}",
            check_type="http",
            target=URL,
            check_config=dict(LIST),
            assignment_mode=mode,
            agent_selector={"tags": ["edge"]},
        )
        db.add(check)
        made.append(check)
    await db.flush()
    return made


async def _edited(db: AsyncSession, check: Check, **changes: str) -> Response:
    """The edit form as opened, `changes` typed in, posted by an editor."""
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        data: dict[str, list[str]] = {}
        for field, value in _posted(page.text, None, **changes):
            data.setdefault(field, []).append(value)
        return await web.post(
            f"/checks/{check.id}/update", data=data, headers={"HX-Request": "true"}
        )


@pytest.mark.parametrize("joins", ["new", "old"])
async def test_a_distributed_check_keeps_running_when_an_agent_joins_the_pool(
    db: AsyncSession, new: Agent, joins: str
) -> None:
    """The second host runs this release, or an earlier one."""
    new.tags = ["edge"]
    checks = await _placed(db, new, "distribute", 12)
    assert await _served(db, new) == {c.id for c in checks}

    second = await base._agent(
        db, "second", new=joins == "new", tags=["edge"], approval_status="pending"
    )
    await AgentCoreService.approve_agent(db, second.id, actor_is_admin=True)
    await db.flush()

    dark = {c.id for c in checks} - await _served(db, new) - await _served(db, second)
    assert not dark, f"{len(dark)} of 12 checks run on no agent"


@pytest.mark.parametrize("resumed", ["new", "old"])
async def test_a_replicated_check_recovers_when_every_agent_that_runs_it_succeeds(
    db: AsyncSession, new: Agent, resumed: str
) -> None:
    """The site answers 401: both agents fail it by 200. The list is refused while
    the old agent is active, so it is paused, the list saved, and it is resumed."""
    new.tags = ["edge"]
    second = await base._agent(db, "second", new=resumed == "new", tags=["edge"])
    (check,) = await _placed(db, new, "replicate")
    check.check_config = {"expected_status": 200}
    await db.flush()
    start = utc_now() - timedelta(minutes=5)
    for n, agent in enumerate((new, second)):
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                success=False,
                timestamp=start + timedelta(seconds=n),
            )
        )
    second.approval_status = "paused"
    await db.flush()
    await CheckCoreService.update_check(
        db, check.id, CheckUpdate(accepted_statuses=SEVERAL), actor_is_admin=True
    )
    second.approval_status = "active"
    await db.flush()

    latest = None
    for agent in (new, second):
        if check.id not in await _served(db, agent):
            continue
        latest = make_check_result(
            check_id=check.id, agent_id=agent.id, timestamp=utc_now()
        )
        db.add(latest)
    await db.flush()
    assert latest is not None
    view = await CheckOutageCoreService.view(db, check, latest)
    failing = [r.agent_id for r in view.results if not r.success]
    assert not failing, "down for good: held by an agent that is not served the check"


@pytest.mark.parametrize("name", ["plain", "büro-東京", "<img src=x onerror=1>"])
async def test_the_web_form_says_which_agent_whatever_its_name(
    db: AsyncSession, name: str
) -> None:
    agent = await base._agent(db, name, new=False)
    check = await base._stored(db, agent, expected_status=200)
    answer = await _edited(db, check, expected_status="200, 401")
    assert answer.status_code in (400, 422), answer.status_code
    said = answer.text + str(dict(answer.headers))
    assert "<img src=x" not in answer.text
    assert "Several accepted statuses" in said, said[:900]


@pytest.mark.parametrize("typed", ["600", "9" * 5000])
async def test_a_number_that_is_no_status_is_refused_not_an_error(
    db: AsyncSession, new: Agent, typed: str
) -> None:
    check = await base._stored(db, new, expected_status=200)
    answer = await _edited(db, check, expected_status=typed)
    assert answer.status_code in (400, 422), answer.status_code


@pytest.mark.parametrize("stored", ["2xx", 5, {"a": 1}, [], [None], ["ok"]])
async def test_an_odd_stored_list_is_readable_and_clearable(
    db: AsyncSession, api: AsyncClient, new: Agent, stored: object
) -> None:
    check = await base._stored(db, new, accepted_statuses=stored)
    assert (await api.get(f"{CHECKS}/{check.id}")).status_code == 200
    await _served(db, new)
    changed = await api.patch(f"{CHECKS}/{check.id}", json={"expected_status": 204})
    assert changed.status_code == 200, changed.text
    await db.refresh(check)
    assert check.check_config == {"expected_status": 204}


@pytest.mark.parametrize("features", [["accepted-statuses"], []])
async def test_another_field_is_edited_while_the_agent_is_too_old(
    db: AsyncSession, api: AsyncClient, new: Agent, features: list[str]
) -> None:
    """The agent's older image was put back; the operator edits the description."""
    made = await base._create(api, new, accepted_statuses=SEVERAL)
    check = await db.get(Check, UUID(api_body(made)["id"]))
    assert check is not None
    new.features = features
    await db.flush()
    answer = await _edited(db, check, description=str(uuid4()))
    said = answer.text + str(dict(answer.headers))
    assert answer.status_code == 200, said[:900]


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_a_check_no_agent_can_judge_is_still_missed(
    db: AsyncSession, new: Agent, mode: str
) -> None:
    """Every agent went back to an older version: none is served the check, and each
    still counts as the one to run it, so a No Data alert has an agent to name."""
    new.tags = ["edge"]
    (check,) = await _placed(db, new, mode)
    assert await AgentAssignmentCoreService.agents_running(db, check) == [new.id]
    new.features = []
    await db.flush()

    assert await _served(db, new) == set()
    assert await AgentAssignmentCoreService.agents_running(db, check) == [new.id]
    ((_, agents, pool),) = await AgentAssignmentCoreService.assigned_agents_by_check(db)
    assert ([a.id for a in agents], [a.id for a in pool]) == ([new.id], [new.id])
