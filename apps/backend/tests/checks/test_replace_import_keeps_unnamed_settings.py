"""A replace import changes what an entry names and nothing else."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.check_model import Check
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ENTRY: dict[str, Any] = {"name": "web", "check_type": "ping", "target": "127.0.0.2"}
STORED: dict[str, Any] = {
    "interval_seconds": 3600,
    "timeout_seconds": 45,
    "retry_attempts": 0,
    "enabled": False,
    "tags": ["prod", "pager"],
    "description": "runbook: page the DBA",
    "retry_interval_seconds": 90,
}


async def _replaced(
    db: AsyncSession, stored: dict[str, Any] | None = None, **named: Any
) -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, display_name="web", **{**STORED, **(stored or {})}
    )
    db.add(check)
    await db.flush()
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [{**ENTRY, **named}], True, actor_is_admin=True
    )
    assert (outcome["updated"], outcome["errors"]) == (1, []), outcome
    await db.refresh(check)
    return check


def _settings(check: Check) -> dict[str, Any]:
    return {field: getattr(check, field) for field in STORED}


async def test_a_setting_left_out_is_kept(db: AsyncSession) -> None:
    check = await _replaced(db)
    assert check.target == "127.0.0.2"
    assert _settings(check) == STORED


@pytest.mark.parametrize(
    ("named", "changed"),
    [
        ({"enabled": True}, {"enabled": True}),
        ({"interval": 30}, {"interval_seconds": 30}),
        ({"uses_agent_interval": True}, {"interval_seconds": None}),
        (
            {"interval": 30, "uses_agent_interval": True},
            {"interval_seconds": None},
        ),
        (
            {"interval": 30, "uses_agent_interval": False},
            {"interval_seconds": 30},
        ),
        # False alone says only that the check has an interval of its own.
        ({"uses_agent_interval": False}, {}),
        (
            {"timeout": 7, "retry_attempts": 1},
            {"timeout_seconds": 7, "retry_attempts": 1},
        ),
        ({"tags": None, "description": None}, {"tags": None, "description": None}),
    ],
    ids=str,
)
async def test_what_an_entry_names_is_changed_alone(
    db: AsyncSession, named: dict[str, Any], changed: dict[str, Any]
) -> None:
    assert _settings(await _replaced(db, **named)) == {**STORED, **changed}


@pytest.mark.parametrize(
    ("named", "interval"),
    [
        ({}, None),
        ({"uses_agent_interval": True}, None),
        # Its own again, none named: a new check's.
        ({"uses_agent_interval": False}, 60),
        ({"uses_agent_interval": False, "interval": 30}, 30),
    ],
    ids=str,
)
async def test_a_check_at_its_agents_interval_takes_one_of_its_own(
    db: AsyncSession, named: dict[str, Any], interval: int | None
) -> None:
    check = await _replaced(db, {"interval_seconds": None}, **named)
    assert _settings(check) == {**STORED, "interval_seconds": interval}


async def test_a_new_check_takes_the_documented_defaults(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [ENTRY], True, actor_is_admin=True
    )
    (check,) = (await CheckTransferCoreService.export_document(db, agent.id)).checks
    assert (check.interval, check.timeout, check.retry_attempts, check.enabled) == (
        60,
        5,
        2,
        True,
    )
