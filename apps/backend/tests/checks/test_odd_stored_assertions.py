"""A stored list of assertions of any shape is read by every path, so a check a
release before retyped can be opened and mended; and reading a list of patterns holds
up nothing."""

from __future__ import annotations

import time

import pytest
from app.models.agent_model import Agent
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from checks import test_accepted_statuses as base
from checks.test_check_forms_save_what_they_show import _signed_in
from fixtures.factories import make_check
from httpx import AsyncClient
from mcp_server.test_mcp_wire import _call, _headers, _payload, _token, wire_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new = base.api, base.new
ENTRY = {"on": "body", "op": "contains", "value": "Welcome"}


@pytest.mark.parametrize(
    "piece", ["[a-z]", "[!-\uffff]"], ids=["control", "wide_class"]
)
async def test_one_editors_request_never_holds_up_the_server(
    api: AsyncClient, new: Agent, piece: str
) -> None:
    many = (500 - 6) // len(piece)
    asked = [
        {"on": "body", "op": "matches", "value": f"(?i){n:02}" + piece * many}
        for n in range(20)
    ]
    began = time.thread_time()
    made = await base._create(api, new, assertions=asked)
    assert made.status_code == 201, made.text
    assert time.thread_time() - began < 2.0


@pytest.mark.parametrize(
    "stored",
    [
        [{"on": "body", "op": "contains", "value": "x"}, {}],
        [{"query": "a", "op": "between", "value": [1, 2]}],
        [{"query": None, "op": 5, "value": {"b": [None]}}, "x", 3],
    ],
)
@pytest.mark.parametrize("check_type", ["http", "json"])
async def test_an_odd_stored_list_is_read_by_every_path(
    db: AsyncSession, new: Agent, check_type: str, stored: list[object]
) -> None:
    check = make_check(
        agent_id=new.id,
        display_name="odd",
        check_type=check_type,
        target=base.URL,
        check_config={"assertions": stored},
    )
    db.add(check)
    await db.flush()
    async with await _signed_in(db, "editor") as web:
        for form in ("edit-form", "clone-form"):
            page = await web.get(f"/checks/{check.id}/{form}")
            assert page.status_code == 200, (form, page.text[:300])
    assert (await CheckTransferCoreService.export_document(db, new.id)).checks
    for role in ("viewer", "editor"):
        token = await _token(db, role, ["*"])
        async with wire_client() as client:
            read = await client.post(
                "/mcp/",
                headers=_headers(token),
                json=_call("get_check", {"check_id": str(check.id)}),
            )
        assert len(_payload(read)["assertions"]) == len(stored)


@pytest.mark.parametrize(
    "stored", [[ENTRY], ["x"], ENTRY, "Welcome"], ids=["control", "odd", "dict", "text"]
)
async def test_stored_assertions_are_served_or_the_check_fails(
    db: AsyncSession, new: Agent, stored: object
) -> None:
    check = make_check(
        agent_id=new.id,
        display_name="odd",
        check_type="http",
        target=base.URL,
        check_config={"assertions": stored},
    )
    db.add(check)
    await db.flush()
    assert check.assertions, "dropped: the check passes on its status alone"
    assert check.needed_features, "an agent that knows none would pass it"


@pytest.mark.parametrize(
    "stored",
    [[ENTRY], ["x"], [3], [ENTRY, None]],
    ids=["control", "text", "int", "null"],
)
async def test_a_change_of_an_odd_check_is_answered(
    db: AsyncSession, api: AsyncClient, new: Agent, stored: list[object]
) -> None:
    check = make_check(
        agent_id=new.id,
        display_name="odd",
        check_type="http",
        target=base.URL,
        check_config={"assertions": stored},
    )
    db.add(check)
    await db.flush()
    changed = await api.patch(f"{base.CHECKS}/{check.id}", json={"http_method": "POST"})
    assert changed.status_code in (200, 422), changed.text
