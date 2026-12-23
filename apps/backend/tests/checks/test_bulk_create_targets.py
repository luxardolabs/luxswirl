"""A bulk-created check's target is what its type connects to.

The scheme of `ping://host` or `dns://name` names the check type and is no part of
the target: a check stored with it could never run. The preview refuses what the
create refuses. The web form, the admin API and MCP all make their bulk checks here.
"""

from __future__ import annotations

from uuid import UUID

import pytest
import pytest_asyncio
from app.models.check_model import Check
from app.schemas.check_schema import BulkCheckCreateRequest, CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_preview_core_service import CheckPreviewCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "s3cret-pw"


@pytest_asyncio.fixture
async def agent_id(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


@pytest.mark.parametrize(
    ("url", "check_type", "target"),
    [
        ("ping://192.0.2.10", "ping", "192.0.2.10"),
        ("ping://192.0.2.10/", "ping", "192.0.2.10"),
        ("ping://[2001:db8::1]", "ping", "2001:db8::1"),
        ("dns://example.com", "dns", "example.com"),
        ("tcp://192.0.2.10:22", "tcp", "192.0.2.10:22"),
        ("http://192.0.2.10/health", "http", "http://192.0.2.10/health"),
        ("mysql://u:p@192.0.2.10/d", "mysql", "mysql://u:p@192.0.2.10/d"),
    ],
)
async def test_a_bulk_url_makes_a_check_with_the_target_its_type_reads(
    db: AsyncSession, agent_id: UUID, url: str, check_type: str, target: str
) -> None:
    outcome = await CheckCoreService.bulk_create_checks(
        db, agent_id, [BulkCheckCreateRequest(url=url)]
    )
    (made,) = outcome.results
    assert made.check_id is not None, made
    check = await db.get(Check, made.check_id)
    assert check is not None
    assert (check.check_type, check.target) == (check_type, target)
    assert check.record_type == ("A" if check_type == "dns" else None)


@pytest.mark.parametrize(
    ("url", "says"),
    [
        ("ping://192.0.2.10:80", "ping:// and a host alone"),
        ("ping://192.0.2.10/path", "ping:// and a host alone"),
        (f"ping://u:{SECRET}@192.0.2.10", "ping:// and a host alone"),
        ("ping://", "ping:// and a host alone"),
        ("dns://192.0.2.53/example.com", "dns:// and a host alone"),
        ("dns://example.com?type=MX", "dns:// and a host alone"),
        ("json://192.0.2.10/", "make it on its own"),
    ],
)
async def test_a_bulk_url_its_check_could_not_use_is_refused_in_both(
    db: AsyncSession, agent_id: UUID, url: str, says: str
) -> None:
    outcome = await CheckCoreService.bulk_create_checks(
        db, agent_id, [BulkCheckCreateRequest(url=url)]
    )
    (refused,) = outcome.results
    assert refused.check_id is None
    assert refused.error is not None and says in refused.error
    assert SECRET not in refused.error

    (row,) = await CheckPreviewCoreService.bulk_preview_checks(db, [url])
    assert row["validation_status"] == "error"
    assert says in row["validation_message"]


async def test_a_dns_check_that_names_no_record_type_asks_for_a(
    db: AsyncSession, agent_id: UUID
) -> None:
    made = await CheckCoreService.create_check(
        db,
        agent_id,
        CheckCreate(display_name="new", check_type="dns", target="example.com"),
    )
    assert made.record_type == "A"

    ping = make_check(agent_id=agent_id, target="example.com")
    db.add(ping)
    await db.flush()
    turned = await CheckCoreService.update_check(
        db, ping.id, CheckUpdate(check_type="dns")
    )
    assert turned.record_type == "A"
