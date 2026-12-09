"""A list search matches the text typed, character for character.

The searches of agents, users and notification logs run as `ILIKE '%...%'`, where a
backslash escapes and `%` and `_` are wildcards. A name holding one of them must be
found by searching it exactly, and a search of `%` or `_` must not match every row.
Each list is searched through its core service, as the pages and admin API do.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.notification_log_core_service import NotificationLogCoreService
from app.services.core.user_core_service import UserCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_check,
    make_notification_log,
    make_notification_provider,
    make_user,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BACKSLASH = "corp\\web01"
PERCENT = "corp%web01"
UNDERSCORE = "corp_web01"
# What `corp_web01` and `corp%web01` match when `_` and `%` act as wildcards.
CONTROL = "corpxweb01"
OTHER = "other-host"
NAMES = (BACKSLASH, PERCENT, UNDERSCORE, CONTROL, OTHER)

Search = Callable[[AsyncSession, str], Awaitable[set[str]]]


async def _seed_agents(db: AsyncSession) -> None:
    db.add_all([make_agent(agent_name=name) for name in NAMES])
    await db.flush()


async def _search_agents(db: AsyncSession, search: str) -> set[str]:
    agents, total = await AgentCoreService.list_agents(db, search=search, limit=100)
    names = {a.agent_name for a in agents}
    assert total == len(names)
    return names


async def _seed_users(db: AsyncSession) -> None:
    db.add_all([make_user(username=name) for name in NAMES])
    await db.flush()


async def _search_users(db: AsyncSession, search: str) -> set[str]:
    users, total = await UserCoreService().list_users(db, search=search, limit=100)
    names = {u.username for u in users}
    assert total == len(names)
    return names


async def _seed_logs(db: AsyncSession) -> None:
    agent = make_agent()
    alert = make_alert(name="disk-alert")
    provider = make_notification_provider(friendly_name="pager")
    db.add_all([agent, alert, provider])
    await db.flush()
    for name in NAMES:
        check = make_check(agent_id=agent.id, display_name=name)
        db.add(check)
        await db.flush()
        db.add(
            make_notification_log(
                alert_id=alert.id,
                notification_provider_id=provider.id,
                check_result_id=uuid4(),
                check_result_timestamp=utc_now(),
                check_id=check.id,
            )
        )
    await db.flush()


async def _search_logs(db: AsyncSession, search: str) -> set[str]:
    entries, total = await NotificationLogCoreService.get_logs_paginated(
        db, search=search, limit=100
    )
    names = {e.display_name for e in entries if e.display_name is not None}
    assert total == len(entries)
    return names


LISTS = [
    pytest.param(_seed_agents, _search_agents, id="agents"),
    pytest.param(_seed_users, _search_users, id="users"),
    pytest.param(_seed_logs, _search_logs, id="notification_logs"),
]


@pytest.mark.parametrize(("seed", "search"), LISTS)
@pytest.mark.parametrize("name", [BACKSLASH, PERCENT, UNDERSCORE])
async def test_exact_name_finds_only_itself(
    db: AsyncSession,
    seed: Callable[[AsyncSession], Awaitable[None]],
    search: Search,
    name: str,
) -> None:
    await seed(db)

    assert await search(db, name) == {name}


@pytest.mark.parametrize(("seed", "search"), LISTS)
@pytest.mark.parametrize(
    ("term", "expected"),
    [("\\", BACKSLASH), ("%", PERCENT), ("_", UNDERSCORE)],
)
async def test_special_character_is_literal(
    db: AsyncSession,
    seed: Callable[[AsyncSession], Awaitable[None]],
    search: Search,
    term: str,
    expected: str,
) -> None:
    await seed(db)

    assert await search(db, term) == {expected}


@pytest.mark.parametrize(("seed", "search"), LISTS)
async def test_plain_substring_still_matches(
    db: AsyncSession,
    seed: Callable[[AsyncSession], Awaitable[None]],
    search: Search,
) -> None:
    await seed(db)

    assert await search(db, "WEB01") == {BACKSLASH, PERCENT, UNDERSCORE, CONTROL}
    assert await search(db, "other") == {OTHER}
