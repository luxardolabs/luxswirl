"""A check's failed results alone, and a headline on every notice, over MCP and the
admin API."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.alert_state import (
    AGENT_OFFLINE,
    CHECK_SILENT,
    PARENT_DOWN,
    THRESHOLD_BREACHED,
    told_before,
)
from app.core.datetime_utils import utc_now
from app.models.notification_log_model import NotificationLog
from app.services.core.notification_core_service import check_notification
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.web_client import web_client_as
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _five_results(db: AsyncSession) -> str:
    """Two failures among five results, one a minute; the check's id."""
    agent, check = await setup_agent_with_check(db)
    now = utc_now()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=now - timedelta(minutes=minutes),
            success=minutes not in (1, 3),
        )
        for minutes in range(5)
    )
    await db.flush()
    return str(check.id)


@pytest.mark.parametrize(
    ("asked", "count"),
    [({}, 5), ({"success": None}, 5), ({"success": False}, 2), ({"success": True}, 3)],
)
async def test_get_check_results_keeps_to_the_outcome_asked_for(
    db: AsyncSession, asked: dict[str, Any], count: int
) -> None:
    check_id = await _five_results(db)
    token = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]

    async with mcp_client(token) as mcp:
        page = await mcp.call(
            "get_check_results", {"check_id": check_id, "per_page": 1, **asked}
        )

    assert page["total"] == count
    assert len(page["items"]) == 1
    if asked.get("success") is not None:
        assert page["items"][0]["success"] is asked["success"]


async def test_get_check_results_refuses_an_outcome_that_is_no_boolean(
    db: AsyncSession,
) -> None:
    check_id = await _five_results(db)
    token = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]

    async with mcp_client(token) as mcp:
        refused = await mcp.refused(
            "get_check_results", {"check_id": check_id, "success": "no"}
        )

    assert "success must be true or false" in refused


@pytest.mark.parametrize(
    ("query", "count"), [("", 5), ("?success=", 5), ("?success=false", 2)]
)
async def test_the_results_route_keeps_to_the_outcome_asked_for(
    db: AsyncSession, query: str, count: int
) -> None:
    check_id = await _five_results(db)
    token = (await make_mcp_token(db, "viewer", ["checks:read"]))[1]

    async with web_client_as(db, "viewer") as client:
        response = await client.get(
            f"/api/v1/admin/checks/{check_id}/results{query}",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200, response.text
    assert api_body(response)["total"] == count


async def _notices(db: AsyncSession) -> list[dict[str, Any]]:
    token = (await make_mcp_token(db, "viewer", ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        said = await mcp.call("what_happened", {"hours": 1})
    return [n for o in said["outages"] for n in o["notices"]] + said["other_notices"]


@pytest.mark.parametrize(
    ("state", "success", "headline"),
    [
        ("status:down", False, "web is DOWN"),
        ("status:up", True, "web is UP"),
        (PARENT_DOWN, False, "web is DOWN"),
        (CHECK_SILENT, False, "web is NO DATA"),
        (THRESHOLD_BREACHED, True, "web is UP"),
        (told_before("status:down"), None, "About web"),
        (None, False, "web is DOWN"),
    ],
)
async def test_a_notice_whose_row_keeps_no_message_says_what_its_row_knows(
    db: AsyncSession, state: str | None, success: bool | None, headline: str
) -> None:
    """One held back when it was decided never had a message."""
    _, check = await setup_agent_with_check(db, display_name="web")
    alert, provider = make_alert(name="Ops"), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=None,
            check_id=check.id,
            check_success=success,
            status="suppressed",
            error_message="Suppressed: parent check 'db' is down",
            notification_hash=state,
        )
    )
    await db.flush()

    (notice,) = await _notices(db)

    assert notice["headline"] == headline
    assert notice["why_not_sent"] == "Suppressed: parent check 'db' is down"


@pytest.mark.parametrize(
    ("deleted", "headline"),
    [(False, "edge-1 is OFFLINE"), (True, "A deleted agent is OFFLINE")],
)
async def test_a_notice_about_an_agent_names_it(
    db: AsyncSession, deleted: bool, headline: str
) -> None:
    agent = make_agent(agent_name="edge-1")
    alert, provider = make_alert(name="Ops"), make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=None,
            agent_id=agent.id,
            check_success=False,
            status="suppressed",
            notification_hash=AGENT_OFFLINE,
        )
    )
    await db.flush()
    if deleted:
        await db.execute(delete(type(agent)).where(type(agent).id == agent.id))

    (notice,) = await _notices(db)

    assert notice["headline"] == headline


@pytest.mark.parametrize(
    ("name", "shown"), [("site-a", "site-a"), (None, "luxswirl_agent")]
)
async def test_a_notification_names_the_agent_as_the_pages_do(
    db: AsyncSession, name: str | None, shown: str
) -> None:
    """An agent in a container reports the container's hostname: its own name says
    which site it is."""
    agent, check = await setup_agent_with_check(db)
    agent.agent_name, agent.hostname = name, "luxswirl_agent"
    result = make_check_result(check_id=check.id, agent_id=agent.id, success=False)
    result.agent = agent

    assert check_notification(check, result).agent_name == shown


@pytest.mark.parametrize(
    ("trigger", "seen_ago"),
    [("agent_offline", timedelta(hours=1)), ("no_data", timedelta(0))],
)
async def test_a_silence_notice_names_the_agent_as_the_pages_do(
    db: AsyncSession, trigger: str, seen_ago: timedelta
) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    agent.agent_name, agent.hostname = "site-a", "luxswirl_agent"
    agent.last_seen = now - seen_ago
    check.created_at = now - timedelta(days=1)
    alert = make_alert(
        name="Silence", trigger_type=trigger, is_global=True, trigger_config={}
    )
    provider = make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()

    await SilenceAlertCoreService.evaluate(db)

    (row,) = (await db.scalars(select(NotificationLog))).all()
    assert row.payload is not None
    assert row.payload["agent_name"] == "site-a"
