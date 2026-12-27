"""What an http check asserts of its page (`assertions`) is set, shown and carried by
every path, and judged by no agent that cannot: one that does not know the list would
report a site up whatever its page says.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import BulkCheckCreateRequest, CheckUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.views.checks_view_service import ChecksViewService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_ACCEPTED_STATUSES
from checks import test_accepted_statuses as base
from checks.test_check_forms_save_what_they_show import (
    _posted,
    _save,
    _saved,
    _signed_in,
)
from fixtures.envelope import api_body
from fixtures.factories import make_check
from httpx import AsyncClient, Response
from mcp_server.test_mcp_wire import _call, _headers, _payload, _token, wire_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new, old = base.api, base.new, base.old
CHECKS, URL = base.CHECKS, base.URL
WELCOME = {"on": "body", "op": "contains", "value": "Welcome"}
LIST = [{"on": "title", "op": "not_contains", "value": "Sign in"}, WELCOME]
_create, _stored, _names_old_agent = base._create, base._stored, base._names_old_agent


async def test_a_check_is_made_changed_and_read_with_them(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    made = await _create(api, new, assertions=LIST)
    assert made.status_code == 201, made.text
    check_id = api_body(made)["id"]
    assert api_body(made)["assertions"] == LIST
    check = await db.get(Check, UUID(check_id))
    assert check is not None
    assert check.check_config == {"assertions": LIST}

    left_alone = await api.patch(f"{CHECKS}/{check_id}", json={"description": "x"})
    assert api_body(left_alone)["assertions"] == LIST
    replaced = await api.patch(f"{CHECKS}/{check_id}", json={"assertions": [WELCOME]})
    assert api_body(replaced)["assertions"] == [WELCOME]
    cleared = await api.patch(f"{CHECKS}/{check_id}", json={"assertions": None})
    assert api_body(cleared)["assertions"] is None
    await db.refresh(check)
    assert not check.check_config


@pytest.mark.parametrize(
    "bad",
    [
        [],
        "Welcome",
        [{**WELCOME, "op": "is"}],
        [{**WELCOME, "value": ""}],
        [{**WELCOME, "value": "x" * 501}],
        [{**WELCOME, "value": "a\x00"}],
        [{**WELCOME, "case": True}],
        [{**WELCOME, "op": "matches", "value": "("}],
        [WELCOME] * 21,
    ],
)
async def test_what_no_agent_can_judge_is_refused(
    api: AsyncClient, new: Agent, bad: object
) -> None:
    refused = await _create(api, new, assertions=bad)

    assert refused.status_code == 422, refused.text


async def test_a_check_with_no_page_takes_none(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    """Refused, never dropped: a check that silently lost them would pass."""
    ping = {"check_type": "ping", "target": "192.0.2.10"}
    assert (await _create(api, new, assertions=LIST, **ping)).status_code == 422
    head = await _create(api, new, assertions=LIST, http_method="HEAD")
    assert head.status_code == 422

    check = await _stored(db, new, assertions=LIST)
    to_head = await api.patch(f"{CHECKS}/{check.id}", json={"http_method": "HEAD"})
    assert to_head.status_code == 422, to_head.text
    retyped = await api.patch(f"{CHECKS}/{check.id}", json={**ping, "assertions": LIST})
    assert retyped.status_code == 422, retyped.text
    alone = await api.patch(f"{CHECKS}/{check.id}", json=ping)
    assert alone.status_code == 200, alone.text
    await db.refresh(check)
    assert (check.assertions, check.check_config) == (None, {})


async def test_a_clone_asserts_what_its_source_does(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    check = await _stored(db, new, assertions=LIST)

    async def cloned(name: str, **changes: Any) -> Any:
        made = await api.post(
            f"{CHECKS}/{check.id}/clone", json={"display_name": name, **changes}
        )
        assert made.status_code == 201, made.text
        return api_body(made)["assertions"]

    assert await cloned("same") == LIST
    assert await cloned("other", assertions=[WELCOME]) == [WELCOME]
    assert await cloned("none", assertions=None) is None
    assert await cloned("ping", check_type="ping", target="192.0.2.10") is None


async def test_no_agent_too_old_to_judge_them_is_given_them(
    db: AsyncSession, api: AsyncClient, new: Agent, old: Agent
) -> None:
    """The agent of the release before names the accepted statuses alone."""
    old.features = [FEATURE_ACCEPTED_STATUSES]
    await db.flush()
    assert _names_old_agent(await _create(api, old, assertions=LIST))
    check = await _stored(db, old)
    changed = await api.patch(f"{CHECKS}/{check.id}", json={"assertions": LIST})
    assert _names_old_agent(changed)

    listed = await _stored(db, new, assertions=LIST)
    listed.display_name = "listed"
    await db.flush()
    outcome = await CheckCoreService.bulk_modify(
        db, [listed.id], CheckUpdate(), old.id, actor_is_admin=True
    )
    assert "old-agent" in outcome["errors"][0]

    async def served(*features: str) -> dict[UUID, Any]:
        answer = await CheckApiCoreService.check_list_for_agent(
            db, new.id, verified_key_hash=new.api_key_hash, features=features
        )
        return {c.id: c.assertions for c in answer.checks}

    assert await served(FEATURE_ACCEPTED_STATUSES) == {}
    assert await served(*AGENT_FEATURES) == {listed.id: LIST}


async def test_a_stored_list_of_another_shape_is_served_for_the_agent_to_refuse(
    db: AsyncSession, new: Agent
) -> None:
    """Left out, the check would pass on its status alone."""
    check = await _stored(db, new, assertions=[WELCOME, "x"])
    answer = await CheckApiCoreService.check_list_for_agent(
        db, new.id, verified_key_hash=new.api_key_hash, features=AGENT_FEATURES
    )

    assert [c.assertions for c in answer.checks] == [[WELCOME, {}]]
    assert check.needed_features


async def test_bulk_create_and_an_export_carry_them(
    db: AsyncSession, new: Agent, old: Agent
) -> None:
    made = await CheckCoreService.bulk_create_checks(
        db,
        new.id,
        [
            BulkCheckCreateRequest(url=URL, assertions=LIST),
            BulkCheckCreateRequest(url="tcp://192.0.2.10:22", assertions=LIST),
        ],
    )
    assert (made.succeeded, made.failed) == (1, 1), made

    document = await CheckTransferCoreService.export_document(db, new.id)
    (entry,) = [e.model_dump(mode="json") for e in document.checks]
    assert entry["assertions"] == LIST
    third = await base._agent(db, "third", new=True)
    for agent, created in ((third, 1), (old, 0)):
        outcome = await CheckTransferCoreService.bulk_import_checks(
            db, agent.id, [entry], overwrite=False, actor_is_admin=True
        )
        assert outcome["created"] == created, outcome
    (imported,) = await CheckCoreService.list_checks_for_agent(db, third.id)
    assert imported.assertions == LIST

    # Replaced from an export of a check that asserts nothing, it asserts nothing.
    await CheckTransferCoreService.bulk_import_checks(
        db,
        third.id,
        [{**entry, "assertions": None}],
        overwrite=True,
        actor_is_admin=True,
    )
    await db.refresh(imported)
    assert imported.assertions is None


async def test_a_viewer_reads_them_with_credentials_masked(
    db: AsyncSession, new: Agent
) -> None:
    secret = [{**WELCOME, "value": "https://u:hunter2@site.test/?token=abc123"}]
    check = await _stored(db, new, assertions=secret)
    for role, shown in (("viewer", False), ("editor", True)):
        token = await _token(db, role, ["*"])
        async with wire_client() as client:
            read = await client.post(
                "/mcp/",
                headers=_headers(token),
                json=_call("get_check", {"check_id": str(check.id)}),
            )
        (entry,) = _payload(read)["assertions"]
        assert ("hunter2" in entry["value"]) is shown
        assert ("abc123" in entry["value"]) is shown
        assert entry["op"] == "contains"


async def test_an_mcp_client_sets_them(db: AsyncSession, new: Agent) -> None:
    token = await _token(db, "editor", ["*"])

    async def call(tool: str, **arguments: Any) -> Response:
        async with wire_client() as client:
            return await client.post(
                "/mcp/", headers=_headers(token), json=_call(tool, arguments)
            )

    made = _payload(
        await call(
            "create_check",
            agent_id=str(new.id),
            display_name="c",
            check_type="http",
            target=URL,
            assertions=LIST,
        )
    )
    assert made["assertions"] == LIST
    changed = await call(
        "update_check", check_id=made["id"], changes={"assertions": [WELCOME]}
    )
    assert _payload(changed)["assertions"] == [WELCOME]


@pytest.mark.parametrize("action", ["update", "clone"])
async def test_the_form_changes_adds_and_removes_rows(
    db: AsyncSession, new: Agent, action: str
) -> None:
    check = await _stored(db, new, assertions=LIST)
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        rows = [f for f in _posted(page.text) if f[0].startswith("assertion_")]
        assert rows == [
            (f"assertion_{field}", entry[field]) for entry in LIST for field in entry
        ]
        saved = await _saved(
            db,
            web,
            check,
            action,
            None,
            assertion_value="Goodbye",
            assertion_op="matches",
        )
        assert saved.assertions == [
            LIST[0],
            {"on": "body", "op": "matches", "value": "Goodbye"},
        ]

        bare = [f for f in _posted(page.text) if not f[0].startswith("assertion_")]
        added = [("assertion_on", "body"), ("assertion_op", "contains")]
        assert await _save(web, check, "update", [*bare, *added]) == 400
        assert await _save(web, check, "update", bare) == 200
    await db.refresh(check)
    assert check.assertions is None


@pytest.mark.parametrize("action", ["update", "clone"])
async def test_a_form_keeps_the_line_breaks_of_each_assertion_left_alone(
    db: AsyncSession, new: Agent, action: str
) -> None:
    """A browser posts each as one LF, whichever the check has."""
    kept = [{**WELCOME, "value": "a\r\nb"}, {**WELCOME, "value": "c\r\nd"}]
    check = await _stored(db, new, assertions=kept)
    async with await _signed_in(db, "editor") as web:
        form = "edit-form" if action == "update" else "clone-form"
        page = await web.get(f"/checks/{check.id}/{form}")
        fields = [
            (name, value.replace("\r\n", "\n"))
            for name, value in _posted(page.text, None, description="x")
        ]
        typed = [(n, "a\nb!" if v == "a\nb" else v) for n, v in fields]
        assert await _save(web, check, action, typed) == 200
    checks = await CheckCoreService.list_checks_for_agent(db, new.id)
    (saved,) = [c for c in checks if (c.id == check.id) is (action == "update")]
    await db.refresh(saved)
    assert saved.description == "x"
    assert saved.assertions == [{**WELCOME, "value": "a\nb!"}, kept[1]]


async def test_the_forms_bulk_import_gives_each_check_them(
    db: AsyncSession, new: Agent
) -> None:
    requests = ChecksViewService.build_bulk_requests(
        [URL, "http://192.0.2.11/"], ["a", "b"], 60, True, assertions=LIST
    )

    assert [r.assertions for r in requests] == [LIST, LIST]


async def test_an_old_agent_in_a_pool_takes_no_check_it_cannot_judge(
    db: AsyncSession, new: Agent, old: Agent
) -> None:
    old.features = [FEATURE_ACCEPTED_STATUSES]
    new.tags = old.tags = ["edge"]
    check = make_check(
        agent_id=new.id,
        display_name="placed",
        check_type="http",
        target=URL,
        check_config={"assertions": LIST},
        assignment_mode="replicate",
        agent_selector={"tags": ["edge"]},
    )
    db.add(check)
    await db.flush()

    assert (await AgentAssignmentCoreService.placement(db))[check.id] == [new.id]
