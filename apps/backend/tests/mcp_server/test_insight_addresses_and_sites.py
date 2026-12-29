"""What is shown of the addresses an error quotes, and whose notices tell of an outage
when sites, retention or many checks at once make its start hard to find."""

from __future__ import annotations

import re
import time
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.core.target_origin import masked_error
from app.notifications.providers.base import NotificationContext
from app.services.core.notification_core_service import kept_payload
from app.shared.credential_mask import mask_url_paths
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_notification_log,
    make_notification_provider,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MIN = timedelta(minutes=1)
SECRET = "zq81hhv0"


def _viewer(error: str, target: str) -> str:
    return masked_error(error, None, ran_synthetic=False, configured=(target, None))


# ── The host a viewer is told ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("target", "quoted", "host"),
    [
        ("https://shop.test", "https://other.test/x", "other.test"),
        ("https://shop.test", "https://shop.testing.lan/x", "shop.testing.lan"),
        ("https://shop.test", "https://shop.test:8443/x", "shop.test:8443"),
        ("http://10.0.0.1", "http://10.0.0.10/x", "10.0.0.10"),
        ("http://10.0.0.1:80", "http://10.0.0.1:8080/x", "10.0.0.1:8080"),
    ],
    ids=["control", "longer-host", "port", "ip", "longer-port"],
)
def test_viewer_is_told_the_host_that_failed(
    target: str, quoted: str, host: str
) -> None:
    shown = _viewer(f"redirected to {quoted}, which refused", target)
    assert re.search(rf"//{re.escape(host)}(?![\w.:-]*\w)", shown), shown


# ── A URL that holds a quote ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        f"https://shop.test/k/a'b/{SECRET}",
        f"https://shop.test/odata/Users('bob')/feed/{SECRET}",
        f"https://shop.test/odata/Users('bob'),{SECRET}",
        f"https://shop.test/find?q='a'&u={SECRET}",
        f"https://shop.test/k/a'-b/{SECRET}",
        f"https://shop.test/k/a'.{SECRET}",
        f"https://shop.test/k/''{SECRET}",
        f"https://shop.test/k/a<b>/{SECRET}",
        f"https://[2001:db8::1]:8443/k/{SECRET}",
        f"https://u:p'w@shop.test/k/{SECRET}",
    ],
    ids=[
        "control", "odata", "odata-comma", "quoted-query", "dash", "dot",
        "two-quotes", "angle", "ipv6", "userinfo",
    ],
)  # fmt: skip
def test_no_path_of_a_url_with_a_quote(url: str) -> None:
    shown = _viewer(f"Cannot connect to {url} now", "https://now.test/other")
    assert SECRET not in shown, shown


@pytest.mark.parametrize(
    "error",
    [
        "Cannot connect to 'https://a.test/x', retry in 5 s",
        "{'url':'https://a.test/x','why':'retry in 5 s'}",
        '{"url":"https://a.test/x","why":"retry in 5 s"}',
        '{\\"url\\":\\"https://a.test/x\\",\\"why\\":\\"retry in 5 s\\"}',
        "<a href='https://a.test/x'>retry in 5 s</a>",
        "[https://a.test/x] retry in 5 s",
    ],
)
def test_text_beside_a_url_stays(error: str) -> None:
    shown = _viewer(error, "https://now.test/other")
    assert "retry in 5 s" in shown, shown


# ── A kept message ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("https://shop.test/a", f"refused https://shop.test/k/{SECRET}"),
        ("https://shop.test/k/", f"refused https://shop.test/k/{SECRET}"),
        ("https://shop.test/", f"refused https://shop.test/{SECRET}"),
    ],
    ids=["control", "prefix", "root"],
)
def test_kept_message_holds_no_path(target: str, error: str) -> None:
    kept = kept_payload(_context(target, error))
    assert SECRET not in str(kept), kept["error_message"]


def test_kept_viewer_error_is_whole() -> None:
    kept = kept_payload(_context("https://shop.test/", "x"))
    assert kept["viewer_error"] == "refused https://shop.test/...", kept


def _context(target: str, error: str) -> NotificationContext:
    return NotificationContext(
        check_name="c",
        check_type="http",
        target=target,
        agent_id=None,
        agent_name=None,
        status="error",
        success=False,
        latency_ms=None,
        timestamp=utc_now().isoformat(),
        error_message=error,
        viewer_error=_viewer("refused https://shop.test/", target),
    )


# ── Time on hostile text ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "unit",
    ["a://b'c", "a://b", "'a", "a://b/'", "''", "https://s.t/k/", "a.", "://", '"/',
     "a://b:c'd@", "https://s.t/k/'a'"],
)  # fmt: skip
def test_hostile_text_is_read_in_line(unit: str) -> None:
    def took(size: int) -> float:
        hostile = (unit * (size // len(unit) + 1))[:size]
        began = time.process_time()
        _viewer(hostile, "https://s.t/k/")
        mask_url_paths("a://b/" + hostile)
        return time.process_time() - began

    took(1000)
    small, large = took(65_536), took(262_144)
    # An error holds 64 KB at most; four times that takes about four times as long.
    assert small < 0.5 and large < 12 * small + 0.02, (small, large)


@pytest.mark.parametrize("size", [40, 60_000], ids=["control", "long-nameserver"])
def test_a_long_nameserver_costs_little(size: int) -> None:
    began = time.process_time()
    for each in range(20):
        name = f"https://ns{each}.test/" + "a-b." * (size // 4)
        masked_error(
            "timed out",
            {"dns": {"nameserver": name}},
            ran_synthetic=False,
            configured=("example.test", None),
        )
    spent = time.process_time() - began
    assert spent < 1, spent


# ── Old outages ───────────────────────────────────────────────────────────────


async def _call(db: AsyncSession, tool: str, **arguments: Any) -> Any:
    token = (await make_mcp_token(db, "viewer", ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


async def _alert(db: AsyncSession, checks: list[Any], **fields: Any) -> tuple[Any, Any]:
    alert, provider = make_alert(name="Ops", **fields), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add_all(
        make_alert_check_mapping(alert_id=alert.id, check_id=check.id)
        for check in checks
    )
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()
    return alert, provider


def _notice(
    alert: Any, provider: Any, check: Any, decided_on: Any, **fields: Any
) -> Any:
    return make_notification_log(
        **{
            "alert_id": alert.id,
            "notification_provider_id": provider.id,
            "check_result_id": None,
            "check_result_timestamp": decided_on,
            "check_id": check.id,
            "check_success": False,
            "sent_at": decided_on,
            "notification_hash": "status:down",
            "reached": True,
            **fields,
        }
    )


async def _fill(
    db: AsyncSession, check: Any, agent: Any, start: Any, end: Any, every: int, up: bool
) -> None:
    await db.execute(
        text(
            "INSERT INTO check_results"
            " (id, timestamp, agent_id, check_id, success, latency_ms)"
            " SELECT gen_random_uuid(), t, :agent, :check, :up, 5"
            " FROM generate_series(CAST(:start AS timestamptz),"
            " CAST(:end AS timestamptz) - interval '1 second',"
            " make_interval(secs => :every)) t"
        ),
        {
            "agent": agent.id,
            "check": check.id,
            "up": up,
            "start": start,
            "end": end,
            "every": every,
        },
    )


async def _replicates(
    db: AsyncSession, interval: int, sites: int, count: int = 1
) -> tuple[list[Any], list[Any]]:
    agents = [make_agent(tags=["edge"]) for _ in range(sites)]
    db.add_all(agents)
    await db.flush()
    checks = [
        make_check(
            agent_id=agents[0].id,
            interval_seconds=interval,
            assignment_mode="replicate",
            agent_selector={"tags": ["edge"], "match": "all"},
        )
        for _ in range(count)
    ]
    db.add_all(checks)
    await db.flush()
    return checks, agents


@pytest.mark.integration
@pytest.mark.parametrize("late", [False, True], ids=["control", "told-late"])
async def test_a_buffered_outage_told_after_the_others_recovery(
    db: AsyncSession, late: bool
) -> None:
    """Site two was down from 14 to 11 days ago. Site one went down 12 days ago and is
    down still: their failures overlap, so that is one outage, of 14 days. The alert
    told of it, `late` once its agent, cut off from the server, sent what it had
    buffered, after site two's recovery was told."""
    now = utc_now()
    (check,), (one, two) = await _replicates(db, 600, 2)
    await _fill(db, check, one, now - 20 * DAY, now - 12 * DAY, 600, True)
    await _fill(db, check, one, now - 12 * DAY, now, 600, False)
    shift = 3 * MIN
    await _fill(db, check, two, now - 20 * DAY + shift, now - 14 * DAY, 600, True)
    await _fill(db, check, two, now - 14 * DAY + shift, now - 11 * DAY, 600, False)
    await _fill(db, check, two, now - 11 * DAY + shift, now, 600, True)
    alert, provider = await _alert(db, [check])
    db.add(_notice(alert, provider, check, now - 14 * DAY + shift))
    if late:
        db.add(
            _notice(
                alert,
                provider,
                check,
                now - 11 * DAY + shift,
                check_success=True,
                notification_hash="status:up",
            )
        )
        db.add(_notice(alert, provider, check, now - 12 * DAY, sent_at=now - 10 * DAY))
    else:
        db.add(_notice(alert, provider, check, now - 12 * DAY))
    await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=24))["outages"]
    seen = {k: outage[k] for k in ("state", "told", "duration_seconds")}
    assert outage["told"], seen
    assert 13.9 * 86_400 < outage["duration_seconds"] < 14.1 * 86_400, seen


@pytest.mark.integration
@pytest.mark.parametrize("gap", [0, 3], ids=["control", "agent-off-at-the-edge"])
async def test_an_outage_older_than_the_results_kept(
    db: AsyncSession, gap: int
) -> None:
    """Results are kept 30 days. Site two has been down 45 days and was told of at
    once; its agent was switched off for `gap` days as far back as results go."""
    now = utc_now()
    (check,), (one, two) = await _replicates(db, 600, 2)
    one.first_seen = two.first_seen = now - 60 * DAY
    await _fill(db, check, one, now - 30 * DAY, now, 600, True)
    await _fill(db, check, two, now - (30 - gap) * DAY + 3 * MIN, now, 600, False)
    alert, provider = await _alert(db, [check])
    db.add(_notice(alert, provider, check, now - 45 * DAY))
    await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=24))["outages"]
    seen = {k: outage[k] for k in ("state", "told", "duration_seconds")}
    assert outage["told"], seen
    assert outage["duration_seconds"] > 44 * 86_400, seen


# ── More minutely checks than there are reads ─────────────────────────────────


@pytest.mark.integration
@pytest.mark.parametrize("count", [5, 8], ids=["control", "eight-checks"])
async def test_minutely_checks_with_an_outage_long_ago(
    db: AsyncSession, count: int
) -> None:
    """Checks run each minute, down for an hour 75 days ago and told of, up until 9
    days ago and down since, told of at once. The alert was off at the first recovery."""
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    now = utc_now()
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [make_check(agent_id=agent.id, interval_seconds=60) for _ in range(count)]
    db.add_all(checks)
    await db.flush()
    alert, provider = await _alert(db, checks)
    for check in checks:
        await _fill(db, check, agent, now - 75 * DAY, now - 75 * DAY + HOUR, 60, False)
        await _fill(db, check, agent, now - 75 * DAY + HOUR, now - 9 * DAY, 3600, True)
        await _fill(db, check, agent, now - 9 * DAY, now, 60, False)
        db.add(_notice(alert, provider, check, now - 75 * DAY))
        db.add(_notice(alert, provider, check, now - 9 * DAY))
    await db.flush()
    outages = (await _call(db, "what_happened", hours=24))["outages"]
    days = [round(each["duration_seconds"] / 86_400) for each in outages]
    assert days == [9] * count, days


@pytest.mark.integration
@pytest.mark.parametrize(
    ("quoted", "host"),
    [("https://sso.lan/in", "sso.lan"), ("https://shop.test:8443/in", ":8443")],
    ids=["control", "another-port"],
)
async def test_viewer_reads_which_address_refused(
    db: AsyncSession, quoted: str, host: str
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type="http", target="https://shop.test")
    db.add(check)
    await db.flush()
    await _fill(db, check, agent, utc_now() - 5 * MIN, utc_now(), 60, False)
    await db.execute(
        text("UPDATE check_results SET error = :error"),
        {"error": f"redirected to {quoted}: connection refused"},
    )
    (outage,) = (await _call(db, "what_happened", hours=1))["outages"]
    assert host in outage["error"], outage["error"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "own", [False, True], ids=["control-same-name", "each-its-own"]
)
async def test_a_page_of_long_nameservers(db: AsyncSession, own: bool) -> None:
    """What reading 50 results of one agent costs the event loop."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type="dns", target="shop.test")
    db.add(check)
    await db.flush()
    await _fill(db, check, agent, utc_now() - 50 * MIN, utc_now(), 60, False)
    await db.execute(
        text(
            "UPDATE check_results SET error = 'timed out', metrics = jsonb_build_object("
            " 'dns', jsonb_build_object('nameserver', repeat('a-b.', 15000) ||"
            " CASE WHEN :own THEN CAST(id AS text) ELSE repeat('x', 36) END))"
        ),
        {"own": own},
    )
    began = time.process_time()
    page = await _call(db, "get_check_results", check_id=str(check.id), per_page=50)
    spent = time.process_time() - began
    assert len(page["items"]) == 50
    assert spent < 3, spent
