"""An http or json check can pass on several statuses, by every path that makes or
changes one, on agents that can judge them.

An agent that does not name the feature would ignore the list, judge by 200 and
report a healthy site down: a check it would run is refused the list, and one that
comes to it later is left out of what it is served.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import ValidationException
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import BulkCheckCreateRequest, CheckUpdate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from checks.test_check_forms_save_what_they_show import (
    _posted,
    _save,
    _saved,
    _signed_in,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient, Response
from mcp_server.test_mcp_wire import _call, _headers, _payload, _token, wire_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"
URL = "http://192.0.2.10/"
SEVERAL = ["200", "401", "3xx"]


async def _agent(db: AsyncSession, name: str, *, new: bool, **fields: Any) -> Agent:
    agent = make_agent(
        agent_name=name, features=list(AGENT_FEATURES) if new else None, **fields
    )
    db.add(agent)
    await db.flush()
    return agent


@pytest_asyncio.fixture
async def new(db: AsyncSession) -> Agent:
    return await _agent(db, "new-agent", new=True)


@pytest_asyncio.fixture
async def old(db: AsyncSession) -> Agent:
    return await _agent(db, "old-agent", new=False)


@pytest_asyncio.fixture
async def api(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=["*"])
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        yield c
    limiter.reset()


async def _create(api: AsyncClient, agent: Agent, **fields: Any) -> Response:
    return await api.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "c",
            "check_type": "http",
            "target": URL,
            **fields,
        },
    )


async def _stored(db: AsyncSession, agent: Agent, **config: Any) -> Check:
    check = make_check(
        agent_id=agent.id,
        display_name="c",
        check_type="http",
        target=URL,
        check_config=config,
    )
    db.add(check)
    await db.flush()
    return check


def _names_old_agent(answer: Response) -> bool:
    return answer.status_code == 422 and "old-agent" in answer.text


async def test_a_check_is_made_with_the_statuses_it_names(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    made = await _create(api, new, accepted_statuses=[200, "401", "3XX", "200"])

    assert made.status_code == 201, made.text
    body = api_body(made)
    assert body["accepted_statuses"] == SEVERAL
    assert body["expected_status"] is None
    check = await db.get(Check, UUID(body["id"]))
    assert check is not None
    assert check.check_config == {"accepted_statuses": SEVERAL}


@pytest.mark.parametrize(
    "bad",
    [
        [],
        ["6xx"],
        ["2x"],
        "200",
        [None],
        ["200", "2xx"] * 11 + [str(n) for n in range(300, 320)],
    ],
)
async def test_statuses_that_name_nothing_are_refused(
    api: AsyncClient, new: Agent, bad: object
) -> None:
    assert (await _create(api, new, accepted_statuses=bad)).status_code == 422


async def test_one_status_and_several_at_once_are_refused(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    both = {"expected_status": 200, "accepted_statuses": ["2xx"]}
    assert (await _create(api, new, **both)).status_code == 422
    check = await _stored(db, new, expected_status=204)
    assert (await api.patch(f"{CHECKS}/{check.id}", json=both)).status_code == 422


@pytest.mark.parametrize(
    ("stored", "change", "left"),
    [
        (
            {"expected_status": 204},
            {"accepted_statuses": SEVERAL},
            {"accepted_statuses": SEVERAL},
        ),
        (
            {"accepted_statuses": SEVERAL},
            {"expected_status": 204},
            {"expected_status": 204},
        ),
        ({"accepted_statuses": SEVERAL}, {"accepted_statuses": None}, {}),
        (
            {"accepted_statuses": SEVERAL},
            {"expected_status": None},
            {"accepted_statuses": SEVERAL},
        ),
        (
            {"accepted_statuses": SEVERAL},
            {"description": "x"},
            {"accepted_statuses": SEVERAL},
        ),
    ],
)
async def test_a_change_and_a_clone_put_one_rule_in_place_of_the_other(
    db: AsyncSession,
    api: AsyncClient,
    new: Agent,
    stored: dict[str, Any],
    change: dict[str, Any],
    left: dict[str, Any],
) -> None:
    check = await _stored(db, new, **stored)

    cloned = await api.post(
        f"{CHECKS}/{check.id}/clone", json={"display_name": "clone", **change}
    )
    assert cloned.status_code == 201, cloned.text
    clone = await db.get(Check, UUID(api_body(cloned)["id"]))
    assert clone is not None
    assert (clone.check_config or {}) == left

    changed = await api.patch(f"{CHECKS}/{check.id}", json=change)
    assert changed.status_code == 200, changed.text
    await db.refresh(check)
    assert (check.check_config or {}) == left


async def test_an_agent_too_old_to_judge_them_is_named_and_nothing_changes(
    db: AsyncSession, api: AsyncClient, new: Agent, old: Agent
) -> None:
    assert _names_old_agent(await _create(api, old, accepted_statuses=SEVERAL))

    check = await _stored(db, old, expected_status=200)
    changed = await api.patch(
        f"{CHECKS}/{check.id}", json={"accepted_statuses": SEVERAL}
    )
    assert _names_old_agent(changed)

    source = await _stored(db, new, accepted_statuses=SEVERAL)
    cloned = await api.post(
        f"{CHECKS}/{source.id}/clone",
        json={"display_name": "clone", "agent_id": str(old.id)},
    )
    assert _names_old_agent(cloned)


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_every_agent_a_selector_reaches_must_judge_them(
    db: AsyncSession, api: AsyncClient, new: Agent, old: Agent, mode: str
) -> None:
    new.tags, old.tags = ["edge", "fresh"], ["edge"]
    await _agent(db, "paused", new=False, tags=["edge"], approval_status="paused")
    await db.flush()
    placed = {"assignment_mode": mode, "accepted_statuses": SEVERAL}

    refused = await _create(api, new, agent_selector={"tags": ["edge"]}, **placed)
    assert _names_old_agent(refused)
    assert "paused" not in refused.text
    made = await _create(api, new, agent_selector={"tags": ["fresh"]}, **placed)
    assert made.status_code == 201, made.text

    widened = await api.patch(
        f"{CHECKS}/{api_body(made)['id']}", json={"agent_selector": {"tags": ["edge"]}}
    )
    assert _names_old_agent(widened)


async def test_a_check_with_several_statuses_does_not_move_to_an_old_agent(
    db: AsyncSession, new: Agent, old: Agent
) -> None:
    check = await _stored(db, new, accepted_statuses=SEVERAL)
    plain = make_check(agent_id=new.id, display_name="plain", target=URL)
    db.add(plain)
    await db.flush()

    outcome = await CheckCoreService.bulk_modify(
        db, [check.id, plain.id], CheckUpdate(), old.id, actor_is_admin=True
    )

    assert (outcome["success_count"], outcome["failure_count"]) == (1, 1), outcome
    assert "old-agent" in outcome["errors"][0]
    await db.refresh(check)
    assert check.agent_id == new.id


async def test_an_old_agent_is_not_served_a_check_it_cannot_judge(
    db: AsyncSession, new: Agent
) -> None:
    listed = await _stored(db, new, accepted_statuses=SEVERAL)
    plain = make_check(agent_id=new.id, display_name="plain", target=URL)
    db.add(plain)
    await db.flush()

    async def served(*features: str) -> dict[UUID, list[str] | None]:
        answer = await CheckApiCoreService.check_list_for_agent(
            db, new.id, verified_key_hash=new.api_key_hash, features=features
        )
        return {c.id: c.accepted_statuses for c in answer.checks}

    assert await served() == {plain.id: None}
    assert await served("something-newer") == {plain.id: None}
    assert await served(*AGENT_FEATURES) == {plain.id: None, listed.id: SEVERAL}


async def test_bulk_create_and_an_export_carry_them(
    db: AsyncSession, new: Agent, old: Agent
) -> None:
    request = BulkCheckCreateRequest(url=URL, accepted_statuses=SEVERAL)
    made = await CheckCoreService.bulk_create_checks(db, new.id, [request])
    assert made.succeeded == 1, made
    refused = await CheckCoreService.bulk_create_checks(db, old.id, [request])
    assert refused.failed == 1
    assert "old-agent" in (refused.results[0].error or "")

    document = await CheckTransferCoreService.export_document(db, new.id)
    (entry,) = [e.model_dump(mode="json") for e in document.checks]
    assert entry["accepted_statuses"] == SEVERAL
    third = await _agent(db, "third", new=True)
    for agent, created in ((third, 1), (old, 0)):
        outcome = await CheckTransferCoreService.bulk_import_checks(
            db, agent.id, [entry], overwrite=False, actor_is_admin=True
        )
        assert outcome["created"] == created, outcome
    assert "old-agent" in outcome["errors"][0]["error"]
    (imported,) = await CheckCoreService.list_checks_for_agent(db, third.id)
    assert imported.accepted_statuses == SEVERAL


async def test_a_type_that_answers_no_status_keeps_none(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    check = await _stored(db, new, accepted_statuses=SEVERAL)
    changed = await api.patch(
        f"{CHECKS}/{check.id}", json={"check_type": "ping", "target": "192.0.2.10"}
    )
    assert changed.status_code == 200, changed.text
    await db.refresh(check)
    assert check.accepted_statuses is None


@pytest.mark.parametrize("action", ["update", "clone"])
@pytest.mark.parametrize(
    ("typed", "left"),
    [
        (None, {"accepted_statuses": SEVERAL}),
        ("200, 401", {"accepted_statuses": ["200", "401"]}),
        ("2XX 401", {"accepted_statuses": ["2xx", "401"]}),
        ("204", {"expected_status": 204}),
        ("", {}),
    ],
)
async def test_the_form_shows_and_saves_one_status_or_several(
    db: AsyncSession, new: Agent, action: str, typed: str | None, left: dict[str, Any]
) -> None:
    kept = {"http_method": "GET", "verify_ssl": True}
    check = await _stored(db, new, **kept, accepted_statuses=SEVERAL)
    changes = {} if typed is None else {"expected_status": typed}
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        assert dict(_posted(page.text))["expected_status"] == "200, 401, 3xx"
        saved = await _saved(db, web, check, action, None, **changes)
    assert saved.check_config == {**kept, **left}


@pytest.mark.parametrize("typed", ["200-299", "ok", "99", "200, 700"])
async def test_the_form_refuses_what_is_no_status(
    db: AsyncSession, new: Agent, typed: str
) -> None:
    check = await _stored(db, new, expected_status=200)
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        fields = _posted(page.text, None, expected_status=typed)
        assert await _save(web, check, "update", fields) == 400
    await db.refresh(check)
    assert check.expected_status == 200


async def test_a_refusal_names_a_few_agents_and_counts_the_rest(
    db: AsyncSession, new: Agent
) -> None:
    for n in range(8):
        await _agent(db, f"edge-{n}", new=False, tags=["edge"])
    check = await _stored(db, new, accepted_statuses=SEVERAL)
    with pytest.raises(ValidationException) as refused:
        await CheckCoreService.update_check(
            db,
            check.id,
            CheckUpdate(assignment_mode="replicate", agent_selector={"tags": ["edge"]}),
            actor_is_admin=True,
        )
    assert refused.value.message.count("edge-") == 5
    assert refused.value.message.endswith("and 3 more")


async def test_an_mcp_client_makes_and_changes_one(
    db: AsyncSession, new: Agent, old: Agent
) -> None:
    token = await _token(db, "editor", ["*"])
    new_id, old_id = str(new.id), str(old.id)

    async def call(tool: str, **arguments: Any) -> Response:
        async with wire_client() as client:
            return await client.post(
                "/mcp/", headers=_headers(token), json=_call(tool, arguments)
            )

    named = {"display_name": "c", "check_type": "http", "target": URL}
    made = _payload(
        await call("create_check", agent_id=new_id, accepted_statuses=SEVERAL, **named)
    )
    await call("update_check", check_id=made["id"], changes={"expected_status": 204})
    db.expire_all()
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    assert check.check_config == {"expected_status": 204}

    refused = await call(
        "create_check", agent_id=old_id, accepted_statuses=SEVERAL, **named
    )
    assert "old-agent" in refused.text
