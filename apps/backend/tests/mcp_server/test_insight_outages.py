"""What the insight tools make of outages that move between agents, start before the
window, or are told late or often; and what the kept messages show across releases."""

from __future__ import annotations

import importlib.util
import json
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import app
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.maintenance_job_model import MaintenanceJob
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.email import EmailNotificationProvider
from app.notifications.providers.homeassistant import HomeAssistantNotificationProvider
from app.notifications.providers.webhook import WebhookNotificationProvider
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.notification_core_service import (
    check_notification,
    kept_payload,
    notification_from_payload,
    notification_payload,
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
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "ssn-078-05-1120"
MIN = timedelta(minutes=1)
# The web pool's statement timeout, in seconds.
TIMEOUT = 5
APP_DIR = Path(str(app.__file__)).parent


async def _call(
    db: AsyncSession, tool: str, role: str = "viewer", **arguments: Any
) -> Any:
    token = (await make_mcp_token(db, role, ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


def _results(
    check: Check, agent: Agent, last: Any, shape: str, step: int = 60, **failed: Any
) -> list[Any]:
    """One result a mark, the last at `last`: `.` up, `x` down."""
    return [
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=last - timedelta(seconds=step * (len(shape) - 1 - place)),
            success=mark == ".",
            **({} if mark == "." else failed),
        )
        for place, mark in enumerate(shape)
    ]


async def _pool(
    db: AsyncSession, mode: str, one: dict[str, Any], two: dict[str, Any]
) -> tuple[Agent, Agent, Check]:
    """Two tagged agents and a check of `mode` on both, owned by the second."""
    first, second = make_agent(tags=["edge"], **one), make_agent(tags=["edge"], **two)
    db.add_all([first, second])
    await db.flush()
    check = make_check(
        agent_id=second.id,
        assignment_mode=mode,
        agent_selector={"tags": ["edge"], "match": "all"},
    )
    db.add(check)
    await db.flush()
    return first, second, check


async def _alert(db: AsyncSession, check: Check, **fields: Any) -> tuple[Any, Any]:
    alert, provider = make_alert(**fields), make_notification_provider()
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


def _log(alert: Any, provider: Any, check: Any, sent_at: Any, **fields: Any) -> Any:
    return make_notification_log(
        **{
            "alert_id": alert.id,
            "notification_provider_id": provider.id,
            "check_result_id": None,
            "check_result_timestamp": None,
            "check_id": check.id if check else None,
            "sent_at": sent_at,
            **fields,
        }
    )


# ── Outages: replicate checks ─────────────────────────────────────────────────


@pytest.mark.parametrize("slow_owner", [True, False])
async def test_an_agent_with_a_slow_clock_fails_now(
    db: AsyncSession, slow_owner: bool
) -> None:
    """One agent's clock runs ten minutes slow, and the check fails there now. The
    lag is read from the check's owner, whichever agent the run is from."""
    now = utc_now()
    lag = {"clock_behind_seconds": 600}
    one, two, check = await _pool(
        db, "replicate", {} if slow_owner else lag, lag if slow_owner else {}
    )
    slow, right = (two, one) if slow_owner else (one, two)
    db.add_all(_results(check, slow, now - 10 * MIN, "..xxx"))
    db.add_all(_results(check, right, now, "....."))
    await db.flush()
    health = await _call(db, "fleet_health")
    (outage,) = (await _call(db, "what_happened"))["outages"]
    assert (health["counts"]["checks_down"], outage["state"]) == (1, "ongoing"), outage


@pytest.mark.parametrize("blip", [False, True])
async def test_an_outage_ends_no_earlier_than_its_last_failure(
    db: AsyncSession, blip: bool
) -> None:
    """One site fails for two hours, then its agent is cut off. The other site has,
    or has not, a five-minute blip in the middle."""
    now = utc_now()
    one, two, check = await _pool(db, "replicate", {}, {})
    db.add_all(_results(check, one, now - 60 * MIN, "." + "x" * 120))
    shape = "." * 60 + ("x" if blip else ".") * 5 + "." * 116
    db.add_all(_results(check, two, now - timedelta(seconds=20), shape))
    await db.flush()
    (outage,) = (await _call(db, "what_happened"))["outages"]
    assert outage["duration_seconds"] >= 119 * 60, outage


@pytest.mark.parametrize("down_now", [False, True])
async def test_a_retired_agents_old_outage_is_over(
    db: AsyncSession, down_now: bool
) -> None:
    """`unknown` is documented as "nothing has reported since": hours have."""
    now = utc_now()
    one, two, check = await _pool(db, "replicate", {}, {})
    db.add_all(_results(check, one, now - timedelta(hours=10), "..x"))
    last = now - timedelta(seconds=20)
    db.add_all(_results(check, two, last, "." * 600 + ("x" if down_now else ".")))
    one.approval_status = "archived"
    await db.flush()
    oldest = (await _call(db, "what_happened"))["outages"][-1]
    assert oldest["state"] == "over", oldest


# ── Outages: a check that moved ───────────────────────────────────────────────


@pytest.mark.parametrize("moved", [False, True])
async def test_an_outage_that_went_on_through_a_failover_is_one(
    db: AsyncSession, moved: bool
) -> None:
    """A distribute check's target is down for two hours; its agent dies half way
    and another of the pool takes over, five minutes later."""
    now = utc_now()
    one, two, check = await _pool(db, "distribute", {}, {})
    if moved:
        one.last_seen = now - 60 * MIN
        db.add_all(_results(check, one, now - 60 * MIN, "." + "x" * 60))
        db.add_all(_results(check, two, now, "x" * 55))
    else:
        db.add_all(_results(check, two, now, "." + "x" * 119))
    await db.flush()
    outages = (await _call(db, "what_happened"))["outages"]
    seen = [(o["state"], o["duration_seconds"] // 60) for o in outages]
    assert len(outages) == 1, seen


@pytest.mark.parametrize("elsewhere", [False, True])
async def test_two_outages_with_the_check_up_elsewhere_between(
    db: AsyncSession, elsewhere: bool
) -> None:
    """A distribute check fails at one agent, runs well for an hour at another, then
    returns to the first and fails again."""
    now = utc_now()
    one, two, check = await _pool(db, "distribute", {}, {})
    db.add_all(_results(check, one, now - 90 * MIN, "..xxx"))
    between = two if elsewhere else one
    db.add_all(_results(check, between, now - 25 * MIN, "." * 60))
    db.add_all(_results(check, one, now - 10 * MIN, "xxx.."))
    await db.flush()
    outages = (await _call(db, "what_happened"))["outages"]
    seen = [
        (o["state"], o["duration_seconds"] // 60, o["failed_results"]) for o in outages
    ]
    assert len(outages) == 2, seen


# ── Notices ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("hours", [3, 1])
async def test_an_outage_told_before_the_window_reads_as_told(
    db: AsyncSession, hours: int
) -> None:
    """Down for two hours, and told of at once: asked about the last hour."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    began = now - 120 * MIN
    db.add_all(_results(check, agent, now, "." + "x" * 121))
    alert, provider = await _alert(db, check)
    db.add(_log(alert, provider, check, began, check_result_timestamp=began))
    await db.flush()
    (outage,) = (await _call(db, "what_happened", hours=hours))["outages"]
    assert len(outage["notices"]) == 1, outage


async def test_a_buffered_outage_told_inside_the_window(db: AsyncSession) -> None:
    """The agent was cut off: an outage two hours old is told now, still going on."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    began = now - 120 * MIN
    db.add_all(_results(check, agent, now, "." + "x" * 121))
    alert, provider = await _alert(db, check)
    db.add(_log(alert, provider, check, now, check_result_timestamp=began))
    await db.flush()
    said = await _call(db, "what_happened", hours=1)
    assert len(said["outages"][0]["notices"]) == 1, said["other_notices"]


@pytest.mark.parametrize("retriggered", [False, True])
async def test_an_alert_changed_since_did_tell(
    db: AsyncSession, retriggered: bool
) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, now, "..xx.."))
    alert, provider = await _alert(db, check)
    told = now - 3 * MIN
    db.add(
        _log(
            alert,
            provider,
            check,
            told,
            notification_hash="status:down",
            check_result_timestamp=told,
        )
    )
    if retriggered:
        alert.trigger_type = "no_data"
        alert.trigger_config = {"minutes": 10}
    await db.flush()
    (outage,) = (await _call(db, "what_happened"))["outages"]
    assert len(outage["notices"]) == 1


@pytest.mark.parametrize("resends", [10, 1000])
async def test_a_silent_agents_notice_is_not_lost_unsaid(
    db: AsyncSession, resends: int
) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, now, "." + "x" * 60))
    alert, provider = await _alert(db, check)
    offline, _ = await _alert(
        db, check, trigger_type="agent_offline", trigger_config={"minutes": 5}
    )
    db.add(_log(offline, provider, None, now - 180 * MIN, agent_id=agent.id))
    db.add_all(
        [
            _log(
                alert, provider, check, now - timedelta(seconds=n),
                check_result_timestamp=now - timedelta(seconds=n), is_resend=True,
            )
            for n in range(resends)
        ]
    )  # fmt: skip
    await db.flush()
    said = await _call(db, "what_happened")
    assert said["other_notices"] or not said["counted_all"], "left out, and not said"


@pytest.mark.parametrize(("providers", "error"), [(1, 60), (1, 2000), (4, 2000)])
async def test_a_resending_alert_makes_an_answer_of_a_readable_size(
    db: AsyncSession, providers: int, error: int
) -> None:
    """One check down four days, its alert resending each five minutes, a row for each
    provider, the error so many characters long."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(_results(check, agent, now, "." + "x" * 1152, step=300))
    alert, provider = await _alert(db, check)
    row = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        success=False,
        error="refused " * (error // 8),
    )
    kept = kept_payload(check_notification(check, row))
    db.add_all(
        [
            _log(
                alert, provider, check, now - timedelta(minutes=5 * n),
                check_result_timestamp=now - timedelta(minutes=5 * n),
                is_resend=True, payload=kept,
            )
            for n in range(1150)
            for _ in range(providers)
        ]
    )  # fmt: skip
    await db.flush()
    started, cpu = time.monotonic(), time.process_time()
    said = await InsightCoreService.what_happened(db, UserRole.EDITOR, 168, limit=50)
    took = round(time.monotonic() - started, 2)
    held = round(time.process_time() - cpu, 2)
    size = len(said.model_dump_json())
    listed = len(said.outages[0].notices)
    seen = {"bytes": size, "seconds": took, "cpu": held, "notices": listed}
    assert size < 100_000, seen


# ── A bulk delete by filter ───────────────────────────────────────────────────


async def test_a_delete_takes_no_filter_that_changes_by_itself(
    db: AsyncSession,
) -> None:
    now = utc_now()
    agent = make_agent()
    db.add(agent)
    await db.flush()
    seen, other = (make_check(agent_id=agent.id) for _ in range(2))
    db.add_all([seen, other])
    await db.flush()
    db.add_all(_results(seen, agent, now - MIN, "x"))
    db.add_all(_results(other, agent, now - MIN, "."))
    await db.flush()
    token = (await make_mcp_token(db, "editor", ["*:write", "*:read"]))[1]
    async with mcp_client(token) as mcp:
        listed = await mcp.call("list_checks", {"status": "down"})
        assert str(seen.id) in str(listed)
        assert str(other.id) not in str(listed)
        db.add_all(_results(seen, agent, now, "."))
        db.add_all(_results(other, agent, now, "x"))
        await db.flush()
        refused = await mcp.refused(
            "bulk_delete_checks",
            {"filters": {"status": "down"}, "expected_count": 1},
        )
    assert "check_ids" in refused
    assert (await db.scalars(select(MaintenanceJob))).all() == []


# ── What a message says, and to whom ──────────────────────────────────────────


@pytest.mark.parametrize(
    "result",
    [
        {"metrics": '{"metrics_truncated": true}'},
        {"error_kind": "content_mismatch"},
        {"metrics": '{"synthetic": {}}'},
    ],
)
async def test_viewer_error_holds_nothing_the_target_said(
    db: AsyncSession, result: dict[str, Any]
) -> None:
    agent, check = await setup_agent_with_check(db)
    row = make_check_result(
        check_id=check.id, agent_id=agent.id, success=False, error=SECRET, **result
    )
    row.agent = agent
    db.add(row)
    alert, provider = await _alert(db, check)
    payload = kept_payload(check_notification(check, row))
    db.add(
        _log(
            alert, provider, check, row.timestamp, payload=payload,
            check_result_timestamp=row.timestamp,
        )
    )  # fmt: skip
    await db.flush()
    assert SECRET in str(await _call(db, "list_notification_logs", "editor"))
    assert SECRET not in str(await _call(db, "list_notification_logs"))
    assert SECRET not in str(await _call(db, "what_happened"))
    await db.delete(check)
    await db.flush()
    assert SECRET not in str(await _call(db, "list_notification_logs"))


async def test_no_provider_sends_the_viewers_error(db: AsyncSession) -> None:
    agent, check = await setup_agent_with_check(db)
    row = make_check_result(
        check_id=check.id, agent_id=agent.id, success=False, error="refused"
    )
    said = check_notification(check, row)
    said.viewer_error = "ONLY-FOR-VIEWERS"
    url = {"post_url": "https://hook.test/x"}
    webhook = WebhookNotificationProvider(url)
    assistant = HomeAssistantNotificationProvider(url)
    mail = EmailNotificationProvider(
        {
            "hostname": "mail.test",
            "port": 25,
            "security": "none",
            "from_email": "a@example.test",
            "to_email": "b@example.test",
        }
    )
    sent = {
        "webhook": json.dumps(webhook._build_payload(said), default=str),
        "homeassistant": json.dumps(assistant._build_ha_payload(said), default=str),
        "email": mail._build_html_body(said) + mail.format_message(said),
    }
    assert all("refused" in body for body in sent.values()), "control"
    assert [k for k, body in sent.items() if "ONLY-FOR-VIEWERS" in body] == []


async def test_payloads_of_other_releases_are_read(db: AsyncSession) -> None:
    agent, check = await setup_agent_with_check(db)
    row = make_check_result(
        check_id=check.id, agent_id=agent.id, success=False, error=SECRET
    )
    payload = notification_payload(check_notification(check, row))
    # What a rolled-back server meets: a key it does not know.
    assert notification_from_payload({**payload, "later_key": 1}).error_message
    # What an upgraded one meets: a row queued before the keys were.
    older = {k: v for k, v in payload.items() if k not in ("is_test", "viewer_error")}
    alert, provider = await _alert(db, check)
    db.add(_log(alert, provider, check, utc_now(), payload=older, status="pending"))
    await db.flush()
    read = await _call(db, "list_notification_logs")
    assert "Check failed" in str(read)
    assert SECRET not in str(read)


async def test_migration_033_goes_down_and_up(db: AsyncSession) -> None:
    path = APP_DIR.parent / "alembic/versions/033_notification_message_kept.py"
    spec = importlib.util.spec_from_file_location("migration_033", path)
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async def step(name: str) -> str:
        connection = await db.connection()

        def run(sync: Any) -> None:
            with Operations.context(MigrationContext.configure(sync)):
                getattr(migration, name)()

        await connection.run_sync(run)
        return str(
            (
                await db.execute(
                    text(
                        "SELECT col_description('notification_logs'::regclass, attnum) "
                        "FROM pg_attribute WHERE attname = 'payload' "
                        "AND attrelid = 'notification_logs'::regclass"
                    )
                )
            ).scalar_one()
        )

    assert "cleared once delivery ends" in await step("downgrade")
    assert await step("upgrade") == NotificationLog.__table__.c.payload.comment


# ── Slower than usual ─────────────────────────────────────────────────────────


async def test_a_slow_check_is_found(db: AsyncSession) -> None:
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(
        [
            make_check_result(
                check_id=check.id, agent_id=agent.id,
                latency_ms=2000.0 if h == 0 else 200.0,
                timestamp=now - timedelta(hours=h, minutes=m),
            )
            for h in range(48)
            for m in (1, 11, 21, 31, 41, 51)
        ]
    )  # fmt: skip
    await db.flush()
    await _materialize(db)
    assert len((await _call(db, "fleet_health"))["slow"]) == 1


async def _hourly(db: AsyncSession) -> str:
    return str(
        (
            await db.execute(
                text(
                    "SELECT format('%I.%I', materialization_hypertable_schema, "
                    "materialization_hypertable_name) FROM "
                    "timescaledb_information.continuous_aggregates "
                    "WHERE view_name = 'check_results_hourly'"
                )
            )
        ).scalar_one()
    )


async def _materialize(db: AsyncSession) -> None:
    await db.execute(
        text(
            f"INSERT INTO {await _hourly(db)} "
            "(check_id, bucket, check_count, avg_latency, success_rate) "
            "SELECT check_id, time_bucket('1 hour', timestamp), COUNT(*), "
            "AVG(latency_ms), AVG(success::int) * 100 FROM check_results GROUP BY 1, 2"
        )
    )


# ── Query time ────────────────────────────────────────────────────────────────


async def _seed(
    db: AsyncSession, checks: int, minutes: int, failing: str, step: int = 1
) -> list[Any]:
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
            f"  NOT ({failing}), 20 + c.n % 50, "
            f"  CASE WHEN {failing} THEN 'refused' END "
            "FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY AS c(id, n), "
            "  generate_series(0, :minutes, :step) AS m"
        ),
        {"agent": agent.id, "ids": ids, "minutes": minutes - 1, "step": step},
    )
    await db.execute(text("ANALYZE check_results"))
    return ids


async def _timed(work: Any) -> float:
    started = time.monotonic()
    await work
    return round(time.monotonic() - started, 2)


@pytest.mark.parametrize(
    ("checks", "hours", "failing"),
    [
        (1000, 24, "m IN (180, 181)"),
        (1000, 24, "(m * 7 + c.n * 13) % 50 = 0"),
        (1000, 24, "(m * 7 + c.n * 13) % 250 = 0"),
        (150, 168, "(m * 7 + c.n * 13) % 250 = 0"),
    ],
)
async def test_a_few_lost_results_are_read_in_time(
    db: AsyncSession, checks: int, hours: int, failing: str
) -> None:
    """Checks at 60 s; each loses one result in fifty, or in 250, so many hours hold
    both kinds and are read row by row."""
    await _seed(db, checks, hours * 60, failing)
    now = utc_now()
    took = {
        "failure_runs": await _timed(
            OutageHistoryCRUD.failure_runs(db, now - timedelta(hours=hours), limit=5000)
        ),
        "what_happened": await _timed(
            InsightCoreService.what_happened(db, UserRole.VIEWER, hours, limit=50)
        ),
        "fleet_health": await _timed(InsightCoreService.fleet_health(db)),
    }
    assert max(took.values()) < TIMEOUT, took


async def test_checks_dead_for_a_month_are_read_in_time(db: AsyncSession) -> None:
    ids = (await _seed(db, 60, 30 * 1440, "c.n <= 30", step=2))[:30]
    since = utc_now() - timedelta(days=30)
    plain = await _timed(OutageHistoryCRUD.last_successes(db, ids, since))
    chunks = (
        await db.execute(
            text(
                "SELECT count(compress_chunk(c)) FROM "
                "show_chunks('check_results', older_than => INTERVAL '7 days') c"
            )
        )
    ).scalar_one()
    packed = await _timed(OutageHistoryCRUD.last_successes(db, ids, since))
    took = {"plain": plain, "packed": packed, "chunks": chunks}
    assert max(plain, packed) < TIMEOUT / 10, took


async def test_a_week_of_hours_of_a_thousand_checks(db: AsyncSession) -> None:
    ids = await _seed(db, 1000, 60, "false")
    await db.execute(
        text(
            f"INSERT INTO {await _hourly(db)} "
            "(check_id, bucket, check_count, avg_latency, success_rate) "
            "SELECT c, time_bucket('1 hour', now()) - make_interval(hours => h), 60, "
            "20, 100 FROM unnest(CAST(:ids AS uuid[])) c, generate_series(1, 168) h"
        ),
        {"ids": ids},
    )
    now = utc_now()
    took = await _timed(
        OutageHistoryCRUD.response_times(
            db,
            recent_since=now - timedelta(hours=1),
            usual_since=now - timedelta(days=7),
        )
    )
    assert took < TIMEOUT
