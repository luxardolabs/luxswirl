"""One request is held to as many assertions as the server reads in a second or two:
reading them holds up every other request."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.models.agent_model import Agent
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.check_assertion_schema import (
    MAX_ASSERTIONS_AT_ONCE,
    MAX_PATTERN_CHARS_AT_ONCE,
    require_assertions_bounded,
)
from app.shared import check_assertion
from checks import test_accepted_statuses as base
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from mcp_server.test_mcp_wire import _token
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

api, new = base.api, base.new
LONGEST = "a" * check_assertion.MAX_VALUE_CHARS
FULL = [{"on": "body", "op": "matches", "value": LONGEST}] * 20
# As many checks, each with a full list, as one request takes, and one more.
TOO_MANY = MAX_PATTERN_CHARS_AT_ONCE // (20 * len(LONGEST)) + 1


def _asserting(op: str, value: str, count: int) -> list[object]:
    return [{"assertions": [{"on": "body", "op": op, "value": value}]}] * count


@pytest.mark.parametrize(
    ("checks", "taken"),
    [
        ([{"assertions": FULL}] * (TOO_MANY - 1), True),
        ([{"assertions": FULL}] * TOO_MANY, False),
        (_asserting("matches", "a", MAX_ASSERTIONS_AT_ONCE), True),
        (_asserting("matches", "a", MAX_ASSERTIONS_AT_ONCE + 1), False),
        # Every one is counted, and the length of a pattern alone.
        (_asserting("contains", LONGEST, MAX_ASSERTIONS_AT_ONCE), True),
        (_asserting("contains", "a", MAX_ASSERTIONS_AT_ONCE + 1), False),
        # Any shape: each is refused later, by its own entry.
        ([None, {}, {"assertions": "x"}, {"assertions": [1, {"op": "matches"}]}], True),
    ],
)
def test_the_assertions_of_a_request_are_counted_together(
    checks: list[object], taken: bool
) -> None:
    if taken:
        require_assertions_bounded(checks)
        return
    with pytest.raises(ValueError, match="send the checks in several"):
        require_assertions_bounded(checks)


async def test_too_many_are_refused_before_any_is_read(
    db: AsyncSession, new: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[object] = []
    monkeypatch.setitem(check_assertion._VALUES, "matches", read.append)
    names = [f"c{number}" for number in range(TOO_MANY)]
    made = [{"url": f"{base.URL}{name}", "assertions": FULL} for name in names]
    entries: list[dict[str, Any]] = [
        {"name": name, "check_type": "http", "target": base.URL, "assertions": FULL}
        for name in names
    ]

    admin = {"Authorization": f"Bearer {await _token(db, 'admin', ['*'])}"}
    async with web_client_as(db, "admin") as web:
        answers = [
            await web.post(
                "/api/v1/admin/checks/bulk/create",
                json={"agent_id": str(new.id), "items": made},
                headers=admin,
            ),
            await web.post(
                f"/api/v1/admin/agents/{new.id}/checks/import",
                json={"checks": entries},
                headers=admin,
            ),
            await web.post(
                f"/agents/{new.id}/import",
                data={"mode": "merge"},
                files={"file": ("c.json", json.dumps({"checks": entries}))},
            ),
            await _posted_in_bulk(web, new, names),
        ]

    assert [a.status_code for a in answers] == [422, 422, 400, 400]
    for refused in answers[:2]:
        assert [e["type"] for e in refused.json()["errors"]] == ["too_many_assertions"]
    # The page shows it as a message; the panel's is a toast.
    said = [answers[2].text, answers[3].headers["HX-Trigger"]]
    assert all("send the checks in several" in text for text in said), said
    assert read == []
    assert await db.scalar(select(func.count()).select_from(MaintenanceJob)) == 0


async def _posted_in_bulk(web: AsyncClient, agent: Agent, names: list[str]) -> Any:
    """The new-check form's bulk mode: one list of assertions for every URL."""
    return await web.post(
        "/checks/create",
        data={
            "agent_id": str(agent.id),
            "check_type": "http-bulk",
            "bulk_item_url": [f"{base.URL}{name}" for name in names],
            "bulk_item_name": names,
            "assertion_on": ["body"] * 20,
            "assertion_op": ["matches"] * 20,
            "assertion_value": [LONGEST] * 20,
        },
        headers={"HX-Request": "true"},
    )
