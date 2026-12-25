"""What the insight tools and the kept notification messages must hold to, each found by
an attack: nothing a viewer may not read, outages and notices told as they were, and
queries that end inside the statement timeout."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.history_window import MAX_POINTS, bucket_width
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.notification_core_service import (
    check_notification,
    kept_payload,
)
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
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BODY = "ssn-078-05-1120"


async def _call(
    db: AsyncSession, tool: str, role: str = "viewer", **arguments: Any
) -> Any:
    token = (await make_mcp_token(db, role, ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


def _results(
    check: Check, agent: Agent, now: Any, shape: str, step: int = 60, **failed: Any
) -> list[Any]:
    return [
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=now - timedelta(seconds=step * (len(shape) - 1 - place)),
            success=mark == ".",
            **({} if mark == "." else failed),
        )
        for place, mark in enumerate(shape)
    ]


async def _alert(db: AsyncSession, check: Check, **fields: Any) -> tuple[Any, Any]:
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


def _log(alert: Any, provider: Any, check: Check, sent_at: Any, **fields: Any) -> Any:
    return make_notification_log(
        **{
            "alert_id": alert.id,
            "notification_provider_id": provider.id,
            "check_result_id": None,
            "check_result_timestamp": None,
            "check_id": check.id,
            "sent_at": sent_at,
            **fields,
        }
    )


# ── 1. A viewer reads what the results withhold ───────────────────────────────


async def _told_of(db: AsyncSession, check: Check, agent: Agent, **result: Any) -> None:
    """A failing result, and the notification of it as its row keeps it."""
    now = utc_now()
    row = make_check_result(
        check_id=check.id, agent_id=agent.id, timestamp=now, success=False, **result
    )
    row.agent = agent
    db.add(row)
    await db.flush()
    alert, provider = await _alert(db, check)
    db.add(
        _log(
            alert,
            provider,
            check,
            now,
            payload=kept_payload(check_notification(check, row)),
        )
    )
    await db.flush()


async def _viewer_reads(db: AsyncSession, check: Check) -> dict[str, str]:
    check_id = str(check.id)
    return {
        "results": str(await _call(db, "get_check_results", check_id=check_id)),
        "logs": str(await _call(db, "list_notification_logs")),
        "what_happened": str(await _call(db, "what_happened")),
        "explain_alerts": str(await _call(db, "explain_alerts", check_id=check_id)),
    }


async def test_a_viewer_reads_no_response_body_in_a_message(
    db: AsyncSession,
) -> None:
    agent, check = await setup_agent_with_check(
        db, check_type="json", target="https://api.test/v1"
    )
    await _told_of(
        db,
        check,
        agent,
        error=f"Value '{BODY}' does not equal expected 'ok'",
        error_kind="content_mismatch",
    )
    read = await _viewer_reads(db, check)
    assert BODY not in read["results"], "control: the results hide it"
    assert [k for k, v in read.items() if BODY in v] == []


async def test_a_viewer_reads_no_script_text_of_a_check_since_retyped(
    db: AsyncSession,
) -> None:
    agent, check = await setup_agent_with_check(
        db, check_type="synthetic", target="https://api.test"
    )
    check.check_type = "http"
    await db.flush()
    assert check.ran_synthetic is True
    await _told_of(
        db,
        check,
        agent,
        error=f"login failed for {BODY}",
        metrics='{"synthetic": {"status": "failure"}}',
    )
    read = await _viewer_reads(db, check)
    assert BODY not in read["results"], "control: the results hide it"
    assert [k for k, v in read.items() if BODY in v] == []


async def test_an_alerts_own_words_are_kept_without_their_path(
    db: AsyncSession,
) -> None:
    """The column's comment and `kept_payload` promise every address cut to its host."""
    agent, check = await setup_agent_with_check(db)
    row = make_check_result(check_id=check.id, agent_id=agent.id, success=False)
    said = check_notification(check, row)
    said.custom_message = "Runbook: https://wiki.test/share/path-token"
    assert "path-token" not in str(kept_payload(said))


async def test_a_viewer_reads_no_script_text_of_a_synthetic_check(
    db: AsyncSession,
) -> None:
    agent, check = await setup_agent_with_check(
        db, check_type="synthetic", target="https://api.test"
    )
    await _told_of(db, check, agent, error=f"login failed for {BODY}")
    read = await _viewer_reads(db, check)
    assert [k for k, v in read.items() if BODY in v] == []


# ── 6. Which outage a notification is about ───────────────────────────────────


async def test_a_recovery_stands_beside_the_outage_it_ended(db: AsyncSession) -> None:
    """A check at 60 s: down, up, down. The first outage's recovery is decided ten
    seconds after the success that ended it."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, now, "..x.x", error="refused"))
    alert, provider = await _alert(db, check)
    first, up, second = (now - timedelta(seconds=s) for s in (120, 60, 0))
    db.add_all(
        [
            _log(
                alert, provider, check, moment + timedelta(seconds=10),
                check_result_timestamp=moment, check_success=ok,
                payload=kept_payload(
                    check_notification(
                        check,
                        make_check_result(
                            check_id=check.id, agent_id=agent.id, success=ok,
                            timestamp=moment,
                        ),
                    )
                ),
            )
            for moment, ok in ((first, False), (up, True))
        ]
    )  # fmt: skip
    await db.flush()
    newest, older = (await _call(db, "what_happened", hours=1))["outages"]
    said = [[n["headline"] for n in o["notices"]] for o in (newest, older)]
    assert (len(said[0]), len(said[1])) == (0, 2), said


async def test_an_outage_told_late_is_shown_as_told(db: AsyncSession) -> None:
    """The agent buffered the outage while cut off, and reported it three hours on."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    began = now - timedelta(hours=3)
    db.add_all(_results(check, agent, began + timedelta(minutes=4), ".xx.."))
    db.add_all(_results(check, agent, now, ".."))
    alert, provider = await _alert(db, check)
    db.add(
        _log(
            alert, provider, check, now,
            check_result_timestamp=began + timedelta(minutes=1), check_success=False,
        )
    )  # fmt: skip
    await db.flush()
    said = await _call(db, "what_happened")
    (outage,) = said["outages"]
    assert len(outage["notices"]) == 1, said["other_notices"]


async def test_a_fast_clocks_outage_is_shown_as_told(db: AsyncSession) -> None:
    """Four minutes fast: results are taken up to five."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, now + timedelta(minutes=4), "...x"))
    alert, provider = await _alert(db, check)
    db.add(
        _log(
            alert, provider, check, now,
            check_result_timestamp=now + timedelta(minutes=4), check_success=False,
        )
    )  # fmt: skip
    await db.flush()
    said = await _call(db, "what_happened")
    (outage,) = said["outages"]
    assert len(outage["notices"]) == 1, said["other_notices"]


async def test_a_silence_notice_is_about_no_outage(db: AsyncSession) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, now - timedelta(minutes=30), "..x"))
    alert, provider = await _alert(
        db, check, trigger_type="no_data", trigger_config={"minutes": 10}
    )
    db.add(_log(alert, provider, check, now - timedelta(minutes=15)))
    await db.flush()
    said = await _call(db, "what_happened")
    assert (len(said["outages"][0]["notices"]), len(said["other_notices"])) == (0, 1)


async def test_past_a_thousand_notices_an_outage_keeps_its_own(
    db: AsyncSession,
) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    began = now - timedelta(hours=5)
    db.add_all(_results(check, agent, began, "..x", error="refused"))
    db.add_all(_results(check, agent, now, "..."))
    alert, provider = await _alert(db, check)
    db.add(_log(alert, provider, check, began + timedelta(seconds=10)))
    _, noisy = await setup_agent_with_check(db)
    db.add_all(
        [_log(alert, provider, noisy, now - timedelta(seconds=n)) for n in range(1000)]
    )
    await db.flush()
    said = await _call(db, "what_happened")
    (outage,) = said["outages"]
    assert outage["notices"] or not said["counted_all"], (
        "no notice, and nothing in the answer says that any were left out"
    )


# ── 6. Outages, their state and length ────────────────────────────────────────


async def _replicate(db: AsyncSession) -> tuple[Agent, Agent, Check]:
    one, two = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    db.add_all([one, two])
    await db.flush()
    check = make_check(
        agent_id=two.id,
        assignment_mode="replicate",
        agent_selector={"tags": ["edge"], "match": "all"},
    )
    db.add(check)
    await db.flush()
    return one, two, check


async def test_a_retired_agents_last_failure_ends_there(
    db: AsyncSession,
) -> None:
    now = utc_now()
    one, two, check = await _replicate(db)
    db.add_all(_results(check, one, now - timedelta(hours=10, seconds=20), "..x"))
    db.add_all(_results(check, two, now, "." * 600 + "xx", error="now"))
    one.approval_status = "archived"
    await db.flush()
    outages = (await _call(db, "what_happened"))["outages"]
    newest = outages[0]
    assert (len(outages), newest["state"], newest["duration_seconds"] < 300) == (
        2,
        "ongoing",
        True,
    ), newest


async def test_a_retired_agents_failure_is_over_while_the_check_is_up(
    db: AsyncSession,
) -> None:
    now = utc_now()
    one, two, check = await _replicate(db)
    db.add_all(_results(check, one, now - timedelta(hours=10, seconds=20), "..x"))
    db.add_all(_results(check, two, now, "." * 600))
    one.approval_status = "archived"
    await db.flush()
    (outage,) = (await _call(db, "what_happened"))["outages"]
    assert outage["state"] == "over", outage


async def test_a_replicate_check_made_manual_is_not_flapping(db: AsyncSession) -> None:
    """One agent's site was down for ten minutes; the check was then made manual."""
    now = utc_now()
    one, two, check = await _replicate(db)
    back = now - timedelta(hours=1)
    db.add_all(_results(check, one, back - timedelta(seconds=20), "." + "x" * 10 + "."))
    db.add_all(_results(check, two, back, "." * 12))
    await db.flush()
    before = (await _call(db, "what_happened"))["outage_count"]
    check.assignment_mode = "manual"
    check.agent_selector = None
    db.add_all(_results(check, two, now, "." * 5))
    await db.flush()
    after = (await _call(db, "what_happened"))["outage_count"]
    flapping = (await _call(db, "fleet_health"))["counts"]["checks_flapping"]
    assert (before, after, flapping) == (1, 1, 0)


async def test_a_check_down_now_is_in_an_outage(db: AsyncSession) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db, interval_seconds=7200)
    db.add_all(_results(check, agent, now - timedelta(minutes=70), "..xx", step=7200))
    await db.flush()
    down = (await _call(db, "fleet_health"))["counts"]["checks_down"]
    said = await _call(db, "what_happened", hours=1)
    assert (down, said["outage_count"]) == (1, 1)


# ── 6. Whether an alert would tell ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("trigger", "config"),
    [
        ("ssl_cert_expiry", {"days_thresholds": [30]}),
        ("threshold", {"metric": "latency_ms", "operator": ">", "value": 500}),
        ("no_data", {"minutes": 10}),
        ("agent_offline", {"minutes": 10}),
    ],
)
async def test_an_alert_no_outage_fires_would_not_tell_of_one(
    db: AsyncSession, trigger: str, config: dict[str, Any]
) -> None:
    agent, check = await setup_agent_with_check(db, check_type="http")
    db.add_all(_results(check, agent, utc_now(), "..."))
    await _alert(db, check, trigger_type=trigger, trigger_config=config)
    said = await _call(db, "explain_alerts", check_id=str(check.id))
    assert said["would_tell"] is False


async def test_a_held_agents_check_would_not_tell(db: AsyncSession) -> None:
    agent, check = await setup_agent_with_check(db)
    agent.approval_status = "disabled"
    await _alert(db, check)
    said = await _call(db, "explain_alerts", check_id=str(check.id))
    assert said["would_tell"] is False


async def test_a_deleted_provider_is_not_told(db: AsyncSession) -> None:
    _, check = await setup_agent_with_check(db)
    _, provider = await _alert(db, check)
    provider.deleted_at = utc_now()
    await db.flush()
    said = await _call(db, "explain_alerts", check_id=str(check.id))
    assert said["would_tell"] is False


# ── 6. The usual response time ────────────────────────────────────────────────


async def test_fast_failures_do_not_make_a_healthy_check_slow(db: AsyncSession) -> None:
    """Three days of instant 502s, then the service is back at its real 200 ms."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    agent.version = settings.app_version
    db.add_all(
        [
            make_check_result(
                check_id=check.id, agent_id=agent.id, latency_ms=5.0 if bad else 200.0,
                success=not bad, timestamp=now - timedelta(hours=h, minutes=m),
            )
            for h in range(100)
            for m in (1, 11, 21, 31, 41, 51)
            for bad in [3 <= h < 75]
        ]
    )  # fmt: skip
    await db.flush()
    name = (
        await db.execute(
            text(
                "SELECT format('%I.%I', materialization_hypertable_schema, "
                "materialization_hypertable_name) FROM "
                "timescaledb_information.continuous_aggregates "
                "WHERE view_name = 'check_results_hourly'"
            )
        )
    ).scalar_one()
    await db.execute(
        text(
            f"INSERT INTO {name} (check_id, bucket, check_count, avg_latency) "
            "SELECT check_id, time_bucket('1 hour', timestamp), COUNT(*), "
            "AVG(latency_ms) FROM check_results GROUP BY 1, 2"
        )
    )
    slow = (await _call(db, "fleet_health"))["slow"]
    assert slow == []


# ── 2. Bucket widths ──────────────────────────────────────────────────────────


def test_no_window_has_more_buckets_than_asked() -> None:
    worst = []
    for minutes in [*range(1, 43200, 97), 240, 480, 1440, 4320, 29880, 43200]:
        window = timedelta(minutes=minutes)
        for points in (None, 2, 3, 7, 24, 50, 100, 288, 499, 500):
            width = bucket_width(window, points)
            touched = -(-(window + timedelta(minutes=5)) // width) + 1
            if touched > (points or MAX_POINTS):
                worst.append((minutes, points, width, touched))
    assert worst == []


# ── 4. Query time ─────────────────────────────────────────────────────────────


async def _seed(db: AsyncSession, checks: int, hours: int, dead: int = 0) -> list[Any]:
    """`checks` checks at 60 s for `hours`, each failing in the same two minutes three
    hours ago (its agent's network blinked); the first `dead` fail throughout."""
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made = [make_check(agent_id=agent.id) for _ in range(checks)]
    db.add_all(made)
    await db.flush()
    ids = [check.id for check in made]
    await db.execute(
        text(
            "INSERT INTO check_results "
            "(id, check_id, agent_id, timestamp, success, latency_ms, error) "
            "SELECT gen_random_uuid(), c.id, :agent, "
            "  now() - make_interval(mins => m) - make_interval(secs => c.n % 60), "
            "  c.n > :dead AND m NOT IN (180, 181), 20 + c.n % 50, "
            "  CASE WHEN c.n <= :dead OR m IN (180, 181) THEN 'refused' END "
            "FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY AS c(id, n), "
            "  generate_series(0, :minutes) AS m"
        ),
        {"agent": agent.id, "dead": dead, "ids": ids, "minutes": hours * 60 - 1},
    )
    await db.execute(text("ANALYZE check_results"))
    await db.execute(text("SET LOCAL statement_timeout = '60s'"))
    return ids


async def _timed(db: AsyncSession, work: Any) -> float:
    """Seconds `work` takes, let run past the app's 5 s limit to be measured."""
    started = time.monotonic()
    await work()
    return round(time.monotonic() - started, 2)


@pytest.mark.parametrize(("checks", "hours"), [(100, 24), (200, 48)])
async def test_the_queries_end_well_inside_the_statement_timeout(
    db: AsyncSession, checks: int, hours: int
) -> None:
    dead = checks // 20
    ids = await _seed(db, checks, hours, dead)
    now = utc_now()
    took = {
        "what_happened": await _timed(
            db,
            lambda: InsightCoreService.what_happened(
                db, UserRole.VIEWER, hours, limit=50
            ),
        ),
        "failure_runs": await _timed(
            db,
            lambda: OutageHistoryCRUD.failure_runs(
                db, now - timedelta(hours=hours), limit=5000
            ),
        ),
        "fleet_health": await _timed(db, lambda: InsightCoreService.fleet_health(db)),
        "run_counts": await _timed(
            db, lambda: OutageHistoryCRUD.run_counts(db, now - timedelta(hours=6))
        ),
        "last_successes": await _timed(
            db,
            lambda: OutageHistoryCRUD.last_successes(
                db, ids[:dead], now - timedelta(days=30)
            ),
        ),
        "response_times": await _timed(
            db,
            lambda: OutageHistoryCRUD.response_times(
                db,
                recent_since=now - timedelta(hours=1),
                usual_since=now - timedelta(days=7),
            ),
        ),
    }
    assert max(took.values()) < 5, took
