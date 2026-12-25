"""What the insight answers and the notices say of an outage older than their window, of
an agent known by its hostname alone, and of a target the check had when it ran."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from app.core.alert_state import AGENT_OFFLINE, told_before
from app.core.datetime_utils import utc_now
from app.models.notification_log_model import NotificationLog
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MIN = timedelta(minutes=1)
TWO_HOURS = 7200


async def _call(db: AsyncSession, tool: str, **arguments: Any) -> Any:
    token = (await make_mcp_token(db, "viewer", ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


def _results(check: Any, agent: Any, last: Any, shape: str) -> list[Any]:
    """One result each two hours, the last at `last`: `.` up, `x` down."""
    return [
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=last - timedelta(seconds=TWO_HOURS * (len(shape) - 1 - place)),
            success=mark == ".",
        )
        for place, mark in enumerate(shape)
    ]


async def _alert(db: AsyncSession, check: Any, **fields: Any) -> tuple[Any, Any]:
    alert, provider = make_alert(name="Ops", **fields), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=alert.id, check_id=check.id),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    return alert, provider


# ── A replicate check down at one site, run less often than the window is long ────


@pytest.mark.parametrize(
    ("other_shape", "other_last"),
    [
        # Control: the other site has reported nothing.
        ("", 0),
        # The other site is up throughout, five minutes behind the first.
        ("." * 40, 95),
        # The other site was up, and failed once half an hour ago.
        ("." * 40 + "x", 30),
    ],
    ids=["control", "other-site-up", "other-site-fails-in-window"],
)
async def test_one_site_down_for_days_and_told_of(
    db: AsyncSession, other_shape: str, other_last: int
) -> None:
    """Every two hours at two sites: one down five days, told of at once. Asked about
    the last hour, in which that site has not reported."""
    now = utc_now()
    one, two = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    db.add_all([one, two])
    await db.flush()
    check = make_check(
        agent_id=one.id,
        interval_seconds=TWO_HOURS,
        assignment_mode="replicate",
        agent_selector={"tags": ["edge"], "match": "all"},
    )
    db.add(check)
    await db.flush()
    last = now - 90 * MIN
    db.add_all(_results(check, one, last, "." + "x" * 60))
    db.add_all(_results(check, two, now - other_last * MIN, other_shape))
    alert, provider = await _alert(db, check)
    began = last - timedelta(seconds=TWO_HOURS * 59)
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=began,
            check_id=check.id,
            check_success=False,
            sent_at=began,
            notification_hash="status:down",
            reached=True,
        )
    )
    await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=1))["outages"]

    seen = {
        k: outage[k] for k in ("state", "told", "duration_seconds", "began_earlier")
    }
    assert outage["state"] == "ongoing", seen
    assert outage["told"], seen
    assert outage["duration_seconds"] > 4 * 86_400, seen


@pytest.mark.parametrize("days", [5, 9], ids=["control", "past-the-start-search"])
async def test_an_earlier_outages_notice_is_not_this_ones(
    db: AsyncSession, days: int
) -> None:
    """Down 20 days ago for a day and told of; the alert was switched off meanwhile.
    Up for days, then down since `days` ago with nobody told."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db, interval_seconds=600)
    down = 144 * days
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=now - 10 * MIN * place,
            success=not (place <= down or 144 * 19 <= place <= 144 * 20),
        )
        for place in range(144 * 20 + 2)
    )
    alert, provider = await _alert(db, check, is_enabled=False)
    began = now - timedelta(days=20)
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=began,
            check_id=check.id,
            check_success=False,
            sent_at=began,
            notification_hash="status:down",
            reached=True,
        )
    )
    await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=24))["outages"]

    seen = {k: outage[k] for k in ("state", "told", "duration_seconds")}
    assert not outage["told"], seen
    assert outage["duration_seconds"] < (days + 1) * 86_400, seen


# ── Headlines ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "deleted", "state", "success", "headline"),
    [
        ("edge-1", False, AGENT_OFFLINE, False, "edge-1 is OFFLINE"),
        (None, False, AGENT_OFFLINE, False, "luxswirl_agent is OFFLINE"),
        ("edge-1", False, told_before(AGENT_OFFLINE), None, "About edge-1"),
        ("edge-1", True, told_before(AGENT_OFFLINE), None, "About a deleted agent"),
    ],
    ids=["control", "agent-known-by-hostname", "control-before", "deleted-before"],
)
async def test_the_headline_of_a_held_back_agent_notice(
    db: AsyncSession,
    name: str | None,
    deleted: bool,
    state: str,
    success: bool | None,
    headline: str,
) -> None:
    agent = make_agent(agent_name=name, hostname="luxswirl_agent")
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
            check_success=success,
            status="suppressed",
            notification_hash=state,
        )
    )
    await db.flush()
    if deleted:
        await db.execute(delete(type(agent)).where(type(agent).id == agent.id))

    (notice,) = (await _call(db, "what_happened", hours=1))["other_notices"]

    assert notice["headline"].lower() == headline.lower()


@pytest.mark.parametrize("name", ["site-a", None], ids=["control", "hostname-only"])
async def test_an_agent_offline_notification_says_which_agent(
    db: AsyncSession, name: str | None
) -> None:
    """By its name, else its hostname, in the line a person reads."""
    now = utc_now()
    agent = make_agent(
        agent_name=name, hostname="edge-host-7", last_seen=now - timedelta(hours=1)
    )
    alert = make_alert(trigger_type="agent_offline", is_global=True, trigger_config={})
    provider = make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    db.add_all(
        [
            make_check(agent_id=agent.id, created_at=now - timedelta(days=1)),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()

    await SilenceAlertCoreService.evaluate(db)

    (row,) = (await db.scalars(select(NotificationLog))).all()
    assert row.payload is not None
    assert row.payload["check_name"] == f"Agent {name or 'edge-host-7'}"


# ── What a viewer may read ────────────────────────────────────────────────────


@pytest.mark.parametrize("retargeted", [False, True], ids=["control", "retargeted"])
async def test_a_viewer_reads_no_path_of_a_target_the_check_had(
    db: AsyncSession, retargeted: bool
) -> None:
    """An older agent's error, with no kind, quotes the target it was asked for."""
    old = "https://shop.test/k/zq81hhv0-private-path"
    agent, check = await setup_agent_with_check(db, check_type="http", target=old)
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=False,
            error=f"Cannot connect to {old}",
        )
    )
    await db.flush()
    if retargeted:
        check.target = "https://shop.test/k/new-path"
        await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=1))["outages"]

    assert "zq81hhv0" not in outage["error"]
