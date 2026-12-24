"""A check-type setting sent as null is cleared, by every path that changes one.

A change that leaves a setting out keeps it. Sent as null, the check no longer
holds it: a dns check goes back to its nameserver's default port, a database
check stops overriding its target. An import that replaces a check reads its entry
the same way.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_model import Check
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"
TYPES: dict[str, dict[str, Any]] = {
    "http": {"http_method": "POST", "verify_ssl": False, "expected_status": 204},
    "json": {"json_path": "a.b", "expected_value": "1", "http_method": "POST"},
    "dns": {
        "record_type": "MX",
        "nameserver": "192.0.2.53",
        "port": 5353,
        "expect_value": "mail",
    },
    "mysql": {"connection_string": "mysql://u:p@192.0.2.9/d", "query": "SELECT 1"},
    "postgres": {"connection_string": "postgres://u:p@192.0.2.9/d", "query": "x"},
}
TARGETS = {
    "http": "http://192.0.2.10/",
    "json": "http://192.0.2.10/",
    "dns": "example.com",
    "mysql": "mysql://u:p@192.0.2.10/d",
    "postgres": "postgres://u:p@192.0.2.10/d",
}
EACH = [(t, field) for t, fields in TYPES.items() for field in fields]


@pytest_asyncio.fixture
async def agent_id(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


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


async def _check(db: AsyncSession, agent_id: UUID, check_type: str) -> Check:
    check = make_check(
        agent_id=agent_id,
        display_name="c",
        check_type=check_type,
        target=TARGETS[check_type],
        check_config=dict(TYPES[check_type]),
    )
    db.add(check)
    await db.flush()
    return check


def _left(check_type: str, field: str) -> dict[str, Any]:
    left = {k: v for k, v in TYPES[check_type].items() if k != field}
    # A dns query needs a type: with none it asks for A records.
    return {**left, "record_type": "A"} if field == "record_type" else left


@pytest.mark.parametrize(("check_type", "field"), EACH)
async def test_a_patch_with_null_clears_the_setting(
    db: AsyncSession, api: AsyncClient, agent_id: UUID, check_type: str, field: str
) -> None:
    check = await _check(db, agent_id, check_type)
    changed = await api.patch(f"{CHECKS}/{check.id}", json={field: None})
    assert changed.status_code == 200, changed.text
    await db.refresh(check)
    assert check.check_config == _left(check_type, field)


@pytest.mark.parametrize(("check_type", "field"), EACH)
async def test_a_clone_with_null_leaves_the_setting_out(
    db: AsyncSession, api: AsyncClient, agent_id: UUID, check_type: str, field: str
) -> None:
    source = await _check(db, agent_id, check_type)
    made = await api.post(
        f"{CHECKS}/{source.id}/clone", json={"display_name": "clone", field: None}
    )
    assert made.status_code == 201, made.text
    clone = await db.get(Check, UUID(api_body(made)["id"]))
    assert clone is not None
    assert clone.check_config == _left(check_type, field)


async def test_a_clone_with_null_leaves_a_column_empty_and_refuses_one_it_must_hold(
    db: AsyncSession, api: AsyncClient, agent_id: UUID
) -> None:
    source = await _check(db, agent_id, "http")
    source.tags = ["a"]
    source.resend_notification_after = 3
    await db.flush()
    made = await api.post(
        f"{CHECKS}/{source.id}/clone",
        json={
            "display_name": "clone",
            "tags": None,
            "resend_notification_after": None,
        },
    )
    assert made.status_code == 201, made.text
    body = api_body(made)
    assert (body["tags"], body["resend_notification_after"]) == (None, None)
    assert body["retry_interval_seconds"] == source.retry_interval_seconds

    refused = await api.post(
        f"{CHECKS}/{source.id}/clone",
        json={"display_name": "second", "retry_interval_seconds": None},
    )
    assert refused.status_code == 422, refused.text


async def test_a_patch_that_leaves_settings_out_keeps_them(
    db: AsyncSession, api: AsyncClient, agent_id: UUID
) -> None:
    for check_type, stored in TYPES.items():
        check = await _check(db, agent_id, check_type)
        await api.patch(f"{CHECKS}/{check.id}", json={"display_name": check_type})
        await db.refresh(check)
        assert check.check_config == stored


@pytest.mark.parametrize(
    ("entry", "left"),
    [
        ({}, TYPES["http"]),
        ({"http_method": None, "expected_status": None}, {"verify_ssl": False}),
    ],
    ids=["left out", "null"],
)
async def test_an_import_keeps_a_setting_left_out_and_clears_a_null_one(
    db: AsyncSession, agent_id: UUID, entry: dict[str, Any], left: dict[str, Any]
) -> None:
    check = await _check(db, agent_id, "http")
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db,
        agent_id,
        [{"name": "c", "check_type": "http", "target": TARGETS["http"], **entry}],
        overwrite=True,
        actor_is_admin=True,
    )
    assert outcome["updated"] == 1, outcome
    await db.refresh(check)
    assert check.check_config == left
