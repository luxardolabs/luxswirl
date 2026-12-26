"""What a json check asserts of what its queries find (`assertions`) is set, shown and
carried by every path, as an http check's is; its single query keeps working beside."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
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
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new, old = base.api, base.new, base.old
CHECKS, URL = base.CHECKS, base.URL
SENT = [
    {"query": "queue.depth", "op": "lt", "value": 100},
    {"query": "at", "op": "age_lt", "value": " 10 m"},
    {"query": "load", "op": "between", "value": [0, 1.5]},
    {"query": "items", "op": "not_empty"},
    {"query": "up", "op": "eq", "value": True},
]
STORED = [
    {"query": "queue.depth", "op": "lt", "value": "100"},
    {"query": "at", "op": "age_lt", "value": "10m"},
    {"query": "load", "op": "between", "value": ["0", "1.5"]},
    {"query": "items", "op": "not_empty"},
    {"query": "up", "op": "eq", "value": "true"},
]
ON_PAGE = [{"on": "body", "op": "contains", "value": "x"}]


async def _create(api: AsyncClient, agent: Agent, **fields: Any) -> Response:
    return await base._create(api, agent, **{"check_type": "json", **fields})


async def _json_check(db: AsyncSession, agent: Agent, **config: Any) -> Check:
    check = make_check(
        agent_id=agent.id,
        display_name="c",
        check_type="json",
        target=URL,
        check_config=config,
    )
    db.add(check)
    await db.flush()
    return check


async def test_values_are_kept_as_text_however_they_are_sent(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    made = await _create(api, new, assertions=SENT)
    assert made.status_code == 201, made.text
    body = api_body(made)
    assert body["assertions"] == STORED
    assert (body["json_path"], body["expected_value"]) == (None, None)

    again = await api.patch(
        f"{CHECKS}/{body['id']}", json={"assertions": body["assertions"]}
    )
    assert api_body(again)["assertions"] == STORED


async def test_each_type_takes_its_own(
    db: AsyncSession, api: AsyncClient, new: Agent
) -> None:
    assert (await _create(api, new, assertions=ON_PAGE)).status_code == 422
    as_http = await _create(api, new, check_type="http", assertions=SENT)
    assert as_http.status_code == 422

    check = await _json_check(db, new, assertions=STORED)
    mixed = await api.patch(f"{CHECKS}/{check.id}", json={"assertions": ON_PAGE})
    assert mixed.status_code == 422
    # Another type cannot judge what this one asserts: they go with the change.
    changed = await api.patch(f"{CHECKS}/{check.id}", json={"check_type": "http"})
    assert changed.status_code == 200, changed.text
    assert api_body(changed)["assertions"] is None
    both = {"check_type": "json", "assertions": SENT}
    back = await api.patch(f"{CHECKS}/{check.id}", json=both)
    assert api_body(back)["assertions"] == STORED


async def test_no_old_agent_is_given_them(
    api: AsyncClient, new: Agent, old: Agent
) -> None:
    assert base._names_old_agent(await _create(api, old, assertions=SENT))


async def test_an_export_carries_them(db: AsyncSession, new: Agent) -> None:
    await _json_check(db, new, assertions=STORED)
    document = await CheckTransferCoreService.export_document(db, new.id)
    (entry,) = [e.model_dump(mode="json") for e in document.checks]
    assert entry["assertions"] == STORED
    third = await base._agent(db, "third", new=True)
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db, third.id, [entry], overwrite=False, actor_is_admin=True
    )
    assert outcome["created"] == 1, outcome
    (imported,) = await CheckCoreService.list_checks_for_agent(db, third.id)
    assert imported.assertions == STORED


@pytest.mark.parametrize("action", ["update", "clone"])
async def test_the_form_saves_the_rows_it_shows(
    db: AsyncSession, new: Agent, action: str
) -> None:
    check = await _json_check(db, new, assertions=STORED)
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        shown = [v for f, v in _posted(page.text) if f == "assertion_value"]
        assert shown == ["100", "10m", "0, 1.5", "", "true"]
        saved = await _saved(db, web, check, action)
        assert saved.assertions == STORED

        rows = [f for f in _posted(page.text) if not f[0].startswith("assertion_")]
        rows += [("assertion_query", "a"), ("assertion_op", "gt")]
        assert (
            await _save(web, check, "update", [*rows, ("assertion_value", "x")]) == 400
        )
        assert (
            await _save(web, check, "update", [*rows, ("assertion_value", "5")]) == 200
        )
    row = await db.get(Check, UUID(str(check.id)))
    assert row is not None
    await db.refresh(row)
    assert row.assertions == [{"query": "a", "op": "gt", "value": "5"}]
