"""Replacing from an export puts each check back as it was exported.

An export writes a setting the check does not have as null; a replace clears it.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.check_model import Check
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HTTP = {"http_method": "POST", "verify_ssl": False}
MYSQL = {"connection_string": "mysql://u:p@127.0.0.1/d", "query": "SELECT 1"}
# What an edit gave a check of each type after its export: its own settings.
LATER: list[tuple[str, dict[str, Any]]] = [
    ("http", {**HTTP, "expected_status": 500}),
    ("http", {**HTTP, "accepted_statuses": ["200", "4xx"]}),
    ("json", {**HTTP, "json_path": "a.b", "expected_value": "1"}),
    ("dns", {"nameserver": "9.9.9.9", "port": 5353, "expect_value": "1.2.3.4"}),
    ("mysql", MYSQL),
    ("postgres", {"connection_string": "postgres://u:p@127.0.0.1/d", "query": "x"}),
    ("ping", {}),
]


async def _stored(db: AsyncSession, check_type: str, **fields: Any) -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        display_name="web",
        check_type=check_type,
        target="127.0.0.1",
        **fields,
    )
    db.add(check)
    await db.flush()
    return check


async def _export(db: AsyncSession, agent_id: UUID) -> list[dict[str, Any]]:
    document = await CheckTransferCoreService.export_document(db, agent_id)
    return document.model_dump(mode="json")["checks"]


async def _replace(db: AsyncSession, agent_id: UUID, entry: dict[str, Any]) -> Any:
    return await CheckTransferCoreService.bulk_import_checks(
        db, agent_id, [entry], overwrite=True, actor_is_admin=True
    )


@pytest.mark.parametrize(("check_type", "later"), LATER, ids=str)
async def test_a_replace_from_an_export_restores_the_check(
    db: AsyncSession, check_type: str, later: dict[str, Any]
) -> None:
    # A dns query always asks for a type: with none stored, for A records.
    config = {"record_type": "A"} if check_type == "dns" else {}
    check = await _stored(db, check_type, check_config=config)
    (backup,) = await _export(db, check.agent_id)

    check.check_config = {**config, **later}
    check.resend_notification_after = 5
    check.tags = ["later"]
    check.description = "later"
    await db.flush()
    assert await _export(db, check.agent_id) != [backup]

    outcome = await _replace(db, check.agent_id, backup)
    assert (outcome["updated"], outcome["errors"]) == (1, [])
    assert await _export(db, check.agent_id) == [backup]


async def test_a_manual_check_keeps_the_selector_its_mode_had(db: AsyncSession) -> None:
    """Its export names none, as a manual check's places it nowhere."""
    selector = {"tags": ["eu"], "match_mode": "any"}
    check = await _stored(db, "ping", assignment_mode="manual", agent_selector=selector)
    (backup,) = await _export(db, check.agent_id)
    assert backup["agent_selector"] is None
    outcome = await _replace(db, check.agent_id, backup)
    assert (outcome["updated"], outcome["errors"]) == (1, [])
    await db.refresh(check)
    assert (check.assignment_mode, check.agent_selector) == ("manual", selector)


@pytest.mark.parametrize(
    "field",
    ["check_type", "target", "interval", "timeout", "retry_attempts", "enabled"]
    + ["retry_interval_seconds"],
)
async def test_a_null_for_what_every_check_has_is_that_entrys_error(
    db: AsyncSession, field: str
) -> None:
    check = await _stored(db, "http", check_config=dict(HTTP))
    before = await _export(db, check.agent_id)

    outcome = await _replace(
        db,
        check.agent_id,
        {"name": "web", "check_type": "http", "target": "127.0.0.2", field: None},
    )

    (error,) = outcome["errors"]
    assert field in error["error"]
    assert await _export(db, check.agent_id) == before


async def test_a_new_check_reads_a_null_as_left_out(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    entry = {"name": "new", "check_type": "http", "target": "127.0.0.1"}
    outcome = await _replace(
        db,
        agent.id,
        {**entry, "retry_interval_seconds": None, "expected_status": None},
    )
    assert (outcome["created"], outcome["errors"]) == (1, [])
    (made,) = await _export(db, agent.id)
    assert (made["retry_interval_seconds"], made["expected_status"]) == (30, None)
