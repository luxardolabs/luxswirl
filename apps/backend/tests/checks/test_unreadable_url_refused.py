"""A URL whose host the server cannot read is refused when it is saved: the
address a client would reach by it was never vetted."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.check_target_validator import CheckTargetBlockedError
from app.core.exceptions import ValidationException
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.schemas.notification_provider_schema import NotificationProviderCreate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.shared.ssrf import (
    UnallowableTargetError,
    assert_target_allowed,
    extract_hosts,
    url_hosts,
)
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

UNREADABLE = [
    "http://[::1%]@169.254.169.254/latest?x=1#]",
    "http://[::1]x@169.254.169.254/latest",
    "http://[::1/",
]
READABLE = "http://[2001:4860:4860::8888]:80/"


@pytest.mark.unit
@pytest.mark.parametrize("url", UNREADABLE)
@pytest.mark.parametrize("database", [False, True])
def test_no_setting_allows_it(url: str, database: bool) -> None:
    with pytest.raises(UnallowableTargetError) as refused:
        assert_target_allowed(url, block_cloud_metadata=False, database=database)
    assert "169.254" not in str(refused.value)
    assert url_hosts(url) == []


@pytest.mark.unit
def test_a_bracketed_address_and_a_url_with_no_host_are_read() -> None:
    assert extract_hosts(READABLE) == ["2001:4860:4860::8888"]
    assert extract_hosts("file:///etc/hosts") == []


async def _agent(db: AsyncSession) -> Any:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent


@pytest.mark.integration
@pytest.mark.parametrize("url", UNREADABLE)
async def test_a_check_is_not_made_with_it(db: AsyncSession, url: str) -> None:
    agent = await _agent(db)

    with pytest.raises(CheckTargetBlockedError):
        await CheckCoreService.create_check(
            db, agent.id, CheckCreate(display_name="c", check_type="http", target=url)
        )


@pytest.mark.integration
async def test_a_check_is_not_given_it_and_one_stored_with_it_is_still_edited(
    db: AsyncSession,
) -> None:
    agent = await _agent(db)
    check: Check = make_check(agent_id=agent.id, check_type="http", target=READABLE)
    stored: Check = make_check(
        agent_id=agent.id, check_type="http", target=UNREADABLE[1]
    )
    db.add_all([check, stored])
    await db.flush()

    with pytest.raises(CheckTargetBlockedError):
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(target=UNREADABLE[1])
        )
    await CheckCoreService.update_check(db, stored.id, CheckUpdate(description="kept"))
    assert stored.description == "kept"


@pytest.mark.integration
@pytest.mark.parametrize("provider_type", ["webhook", "homeassistant"])
@pytest.mark.parametrize("url", UNREADABLE)
async def test_a_provider_is_not_saved_with_it(
    db: AsyncSession, provider_type: str, url: str
) -> None:
    def named(post_url: str) -> NotificationProviderCreate:
        return NotificationProviderCreate(
            friendly_name="hook",
            provider_type=provider_type,
            config={"post_url": post_url},
        )

    await NotificationCoreService.create_provider(db, named(READABLE))
    with pytest.raises(ValidationException, match="Invalid provider configuration"):
        await NotificationCoreService.create_provider(db, named(url))
