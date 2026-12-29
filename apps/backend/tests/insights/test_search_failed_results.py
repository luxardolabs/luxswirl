"""Failed results found across every check by what they say, over the admin API and MCP,
and what a viewer can and cannot find."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core import failed_result_core_service
from fixtures.factories import (
    make_agent,
    make_check,
    make_check_result,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outages import MINUTE, admin_api
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PATH = "checks/failed-results"
HOUR = timedelta(hours=1)
SECRET = "hunter2-reset-token"


def _failed(check: Check, agent: Agent, at: datetime, **fields: Any) -> Any:
    if isinstance(fields.get("metrics"), dict):
        fields["metrics"] = json.dumps(fields["metrics"])
    return make_check_result(
        check_id=check.id, agent_id=agent.id, timestamp=at, success=False, **fields
    )


async def _found(
    db: AsyncSession, role: str = "viewer", **asked: Any
) -> dict[str, dict[str, Any]]:
    """What a search finds, by the check's name."""
    async with admin_api(db, role) as api:
        said = await api.get(PATH, **asked)
    checks = said["checks"]["items"]
    assert said["result_count"] == sum(each["count"] for each in checks)
    return {each["check_name"]: each for each in checks}


async def _checks(db: AsyncSession, *names: str, **fields: Any) -> tuple[Any, ...]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made = [make_check(agent_id=agent.id, display_name=n, **fields) for n in names]
    db.add_all(made)
    await db.flush()
    return (agent, *made)


async def test_every_certificate_error_of_the_week(db: AsyncSession) -> None:
    now = utc_now()
    agent, web, mail, other = await _checks(db, "web", "mail", "other")
    tls = {"error_kind": "tls_error", "error_type": "connection_error"}
    newest = _failed(web, agent, now - HOUR, error="certificate has expired", **tls)
    db.add_all(
        [
            _failed(web, agent, now - 100 * HOUR, error="self-signed", **tls),
            _failed(web, agent, now - 30 * HOUR, error="self-signed", **tls),
            newest,
            _failed(web, agent, now - 170 * HOUR, error="too old", **tls),
            _failed(mail, agent, now - 50 * HOUR, error="handshake", **tls),
            _failed(other, agent, now - HOUR, error_kind="timeout_error"),
            make_check_result(check_id=other.id, agent_id=agent.id, timestamp=now),
        ]
    )
    await db.flush()
    async with admin_api(db) as api:
        said = await api.get(PATH, error_kind="tls_error", hours=168)
        one = await api.get(PATH, error_kind="tls_error", hours=168, per_page=1, page=2)
    assert [
        (each["check_name"], each["count"]) for each in said["checks"]["items"]
    ] == [("web", 3), ("mail", 1)]
    first = said["checks"]["items"][0]
    assert datetime.fromisoformat(first["first_seen"]) == now - 100 * HOUR
    assert datetime.fromisoformat(first["last_seen"]) == now - HOUR
    assert (first["result_id"], first["error_kind"], first["error_type"]) == (
        str(newest.id),
        "tls_error",
        "connection_error",
    )
    assert (one["result_count"], one["checks"]["total"]) == (4, 2)
    assert [each["check_name"] for each in one["checks"]["items"]] == ["mail"]


async def test_everything_that_answered_503(db: AsyncSession) -> None:
    now = utc_now()
    agent, web, api, _ = await _checks(db, "web", "api", "quiet")
    db.add_all(
        [
            _failed(web, agent, now - HOUR, http_status_code=503),
            _failed(web, agent, now - 2 * HOUR, http_status_code=503),
            _failed(api, agent, now - HOUR, http_status_code=500),
        ]
    )
    await db.flush()
    found = await _found(db, http_status=503)
    assert {name: each["count"] for name, each in found.items()} == {"web": 2}
    assert found["web"]["http_status_code"] == 503


async def test_the_text_is_the_errors_own_characters(db: AsyncSession) -> None:
    now = utc_now()
    agent, web, disk = await _checks(db, "web", "disk")
    db.add_all(
        [
            _failed(web, agent, now - HOUR, error="Reset by Peer"),
            _failed(disk, agent, now - HOUR, error="100% full"),
        ]
    )
    await db.flush()
    assert set(await _found(db, "editor", error_contains="reset by")) == {"web"}
    assert set(await _found(db, "editor", error_contains="%")) == {"disk"}
    assert set(await _found(db, "viewer", error_contains="%")) == {"disk"}


async def test_only_the_checks_asked_for(db: AsyncSession) -> None:
    now = utc_now()
    one, web = await _checks(db, "web", tags=["prod"], check_type="http")
    two, beat = await _checks(db, "beat", check_type="heartbeat")
    db.add_all([_failed(web, one, now - HOUR), _failed(beat, two, now - HOUR)])
    await db.flush()
    assert set(await _found(db)) == {"web", "beat"}
    assert set(await _found(db, tag="prod")) == {"web"}
    assert set(await _found(db, agent_id=str(two.id))) == {"beat"}
    assert set(await _found(db, check_type="heartbeat")) == {"beat"}
    assert set(await _found(db, search="we")) == {"web"}
    assert await _found(db, search="nothing") == {}


# ── What a viewer finds ──────────────────────────────────────────────────────


async def _hiding(db: AsyncSession) -> None:
    """Failed results whose errors, as stored, all hold SECRET."""
    now = utc_now()
    agent, kind, bare, target, old = await _checks(
        db, "kind", "bare", "target", "old agent"
    )
    script = make_check(
        agent_id=agent.id, display_name="script", check_type="synthetic"
    )
    server = make_check(
        agent_id=agent.id,
        display_name="resolver",
        check_config={"nameserver": f"https://dns.example.com/{SECRET}"},
    )
    target.target = f"https://hooks.example.com/{SECRET}"
    db.add_all([script, server])
    await db.flush()
    said = f"Page.goto: https://app.example.com/{SECRET}"
    db.add_all(
        [
            _failed(
                kind, agent, now - HOUR, error=f"got {SECRET}", error_kind="tls_error"
            ),
            _failed(bare, agent, now - HOUR, error=f"GET https://a.b/{SECRET} refused"),
            _failed(target, agent, now - HOUR, error=f"no answer: {target.target}"),
            _failed(
                script,
                agent,
                now - HOUR,
                error=f"Script execution failed: {said}",
                error_kind="unknown_error",
                metrics={"synthetic": {"error_type": "Error"}},
            ),
            # A script's run of a check that is none any more, by its metrics alone.
            _failed(
                old,
                agent,
                now - HOUR,
                error=f"assert {SECRET} in page",
                metrics={"synthetic": {"error_type": "AssertionError"}},
            ),
            _failed(
                old,
                agent,
                now - 2 * HOUR,
                error=f"assert {SECRET} in page",
                metrics={"metrics_truncated": True, "bytes": 70000},
            ),
            _failed(
                server,
                agent,
                now - HOUR,
                error=f"no answer from {server.nameserver}",
                metrics={"dns": {"nameserver": server.nameserver}},
            ),
        ]
    )
    await db.flush()


@pytest.mark.parametrize(
    "part", [SECRET, SECRET[:3], "reset", "app.example.com", "assert ", "execution"]
)
async def test_a_viewer_finds_nothing_by_what_is_hidden(
    db: AsyncSession, part: str
) -> None:
    await _hiding(db)
    assert await _found(db, "viewer", error_contains=part) == {}
    assert await _found(db, "editor", error_contains=part) != {}


@pytest.mark.parametrize(
    ("part", "names"),
    [
        ("tls handshake", {"kind"}),
        ("refused", {"bare"}),
        ("hooks.example.com", {"target"}),
        ("dns.example.com", {"resolver"}),
        ("page.goto", {"script"}),
        ("synthetic check failed", {"script", "old agent"}),
        ("AssertionError", {"old agent"}),
        ("Check failed", {"script", "old agent"}),
    ],
)
async def test_a_viewer_finds_what_they_read(
    db: AsyncSession, part: str, names: set[str]
) -> None:
    await _hiding(db)
    found = await _found(db, "viewer", error_contains=part)
    assert set(found) == names
    assert not any(SECRET in json.dumps(each) for each in found.values())


async def test_a_viewer_is_found_exactly_the_results_they_read_so(
    db: AsyncSession,
) -> None:
    """For each result, the search reads the error the results page shows a viewer."""
    await _hiding(db)
    async with admin_api(db) as api:
        everything = (await api.get(PATH))["checks"]["items"]
        for each in everything:
            page = await api.get(f"checks/{each['check_id']}/results", success=False)
            for shown in {result["error"] for result in page["items"]}:
                expected = [
                    result
                    for result in page["items"]
                    if shown.casefold() in result["error"].casefold()
                ]
                found = await api.get(
                    PATH, error_contains=shown[:255], search=each["check_name"]
                )
                assert found["result_count"] == len(expected), shown


async def test_a_viewer_finds_a_check_by_its_host_alone(db: AsyncSession) -> None:
    agent, check = await _checks(db, "web", target="https://shop.example.com/orders")
    db.add(_failed(check, agent, utc_now() - HOUR))
    await db.flush()
    assert await _found(db, "viewer", search="orders") == {}
    assert set(await _found(db, "editor", search="orders")) == {"web"}
    assert set(await _found(db, "viewer", search="shop.example")) == {"web"}


async def test_odd_stored_metrics_hide_the_error(db: AsyncSession) -> None:
    """Metrics no database reads as JSON, a script's section among them."""
    now = utc_now()
    agent, odd = await _checks(db, "odd")
    db.add_all(
        [
            _failed(
                odd,
                agent,
                now - HOUR,
                error=SECRET,
                metrics='{"synthetic": {"a": "\\u0000"}}',
            ),
            _failed(odd, agent, now - 2 * HOUR, error="plain words", metrics="{oops"),
        ]
    )
    await db.flush()
    assert await _found(db, "viewer", error_contains=SECRET) == {}
    assert (await _found(db, "viewer", error_contains="plain"))["odd"]["count"] == 1


async def test_more_errors_than_a_search_reads(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest are searched, and since when is said."""
    monkeypatch.setattr(failed_result_core_service, "MAX_ERRORS", 5)
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(
        _failed(check, agent, now - hours * HOUR - MINUTE, error=f"took {hours} s")
        for hours in range(1, 60, 6)
    )
    await db.flush()
    async with admin_api(db) as api:
        said = await api.get(PATH, error_contains="took", hours=168)
        whole = await api.get(PATH, hours=168)
    assert (said["result_count"], whole["result_count"]) == (5, 10)
    since = now - datetime.fromisoformat(said["since"])
    assert 25 * HOUR < since <= 31 * HOUR + MINUTE


async def test_longer_errors_than_a_search_reads(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each is masked before it is searched, so long ones are cut off sooner, over the
    days together. An editor's search reads them all."""
    monkeypatch.setattr(
        failed_result_core_service, "MAX_ERROR_TEXT", 500, raising=False
    )
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    db.add_all(
        _failed(check, agent, now - hours * HOUR - MINUTE, error=f"{hours:0100d} took")
        for hours in range(1, 60, 6)
    )
    await db.flush()
    async with admin_api(db) as api:
        said = await api.get(PATH, error_contains="took", hours=168)
    async with admin_api(db, "editor") as api:
        whole = await api.get(PATH, error_contains="took", hours=168)
    assert (said["result_count"], whole["result_count"]) == (4, 10)
    since = now - datetime.fromisoformat(said["since"])
    assert 19 * HOUR < since <= 25 * HOUR + MINUTE


async def test_the_mcp_tool_answers_as_the_route_does(db: AsyncSession) -> None:
    await _hiding(db)
    async with mcp_client(
        (await make_mcp_token(db, "viewer", ["checks:read"]))[1]
    ) as mcp:
        said = await mcp.call("search_failed_results", {"error_kind": "tls_error"})
        nothing = await mcp.call("search_failed_results", {"error_contains": SECRET})
        refused = await mcp.refused("search_failed_results", {"error_kind": "bad_day"})
    assert [each["check_name"] for each in said["checks"]["items"]] == ["kind"]
    assert nothing["result_count"] == 0
    assert "error_kind" in refused


@pytest.mark.parametrize(
    "params",
    [
        {"hours": 169},
        {"http_status": 99},
        {"error_kind": "x"},
        {"error_contains": "\0"},
    ],
)
async def test_a_bad_question_is_refused(
    db: AsyncSession, params: dict[str, Any]
) -> None:
    async with admin_api(db) as api:
        assert (await api.send("GET", PATH, params=params)).status_code == 422


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_a_day_of_a_thousand_checks_is_searched_in_time(
    db: AsyncSession, role: str
) -> None:
    """Checks at 60 s, one in twenty down all day with an error that says how long it
    took: no two alike."""
    agent, check = await setup_agent_with_check(db)
    made = [make_check(agent_id=agent.id) for _ in range(1000)]
    db.add_all(made)
    await db.flush()
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    await db.execute(
        text(
            "INSERT INTO check_results "
            "(id, check_id, agent_id, timestamp, success, latency_ms, error) "
            "SELECT gen_random_uuid(), c.id, :agent, "
            "  now() - make_interval(mins => m), c.n % 20 <> 0, 20, "
            "  CASE WHEN c.n % 20 = 0 THEN 'no answer after ' || m || ' ms' END "
            "FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY AS c(id, n), "
            "  generate_series(1, 1439) AS m"
        ),
        {"agent": agent.id, "ids": [each.id for each in made]},
    )
    await db.execute(text("ANALYZE check_results"))
    await db.execute(text("SET LOCAL statement_timeout = '5s'"))
    started = time.monotonic()
    async with admin_api(db, role) as api:
        said = await api.get(PATH, error_contains="after 77")
    assert said["result_count"] > 0
    assert time.monotonic() - started < 10
