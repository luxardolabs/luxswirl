"""Somebody says that they are on an outage: over the admin API and MCP, whose outage it
is said of, and what it leaves alone."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.core.outage_span import OutageSpan
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.services.core.outage_core_service import OutageCoreService
from fixtures.alert_scene import Wire, make_scene, open_wire
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outages import MINUTE, admin_api
from fixtures.web_client import web_client_as
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
REVISION = (
    Path(__file__).resolve().parents[2]
    / "alembic/versions/050_outage_acknowledgements.py"
)


def _runs(check: Check, agent: Agent, last: Any, shape: str, step: Any = MINUTE) -> Any:
    """A result a mark, the last at `last`: `.` passed, `x` failed."""
    return [
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=last - step * (len(shape) - 1 - place),
            success=mark == ".",
        )
        for place, mark in enumerate(shape)
    ]


async def _down(
    db: AsyncSession, shape: str = "..xxx", **fields: Any
) -> tuple[Check, Agent]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, **fields)
    db.add(check)
    await db.flush()
    db.add_all(_runs(check, agent, utc_now() - timedelta(seconds=20), shape))
    await db.flush()
    return check, agent


async def _outages(db: AsyncSession, hours: int = 24) -> list[dict[str, Any]]:
    async with admin_api(db) as api:
        listed: list[dict[str, Any]] = (await api.get("checks/outages", hours=hours))[
            "outages"
        ]
    return listed


async def _acknowledge(
    db: AsyncSession, check: Check, started_at: str, role: str = "viewer"
) -> Any:
    async with admin_api(db, role) as api:
        return await api.send(
            "POST",
            f"checks/{check.id}/outages/acknowledgement",
            json={"started_at": started_at},
        )


async def _withdraw(db: AsyncSession, check: Check, started_at: str) -> Any:
    async with admin_api(db) as api:
        return await api.send(
            "DELETE",
            f"checks/{check.id}/outages/acknowledgement",
            params={"started_at": started_at},
        )


async def _count(db: AsyncSession) -> int:
    return (
        await db.execute(select(func.count()).select_from(OutageAcknowledgement))
    ).scalar_one()


async def test_it_shows_who_is_on_it_and_since_when(db: AsyncSession) -> None:
    """A viewer may say so, as a viewer may snooze."""
    check, _ = await _down(db)
    (before,) = await _outages(db)
    assert before["acknowledgement"] is None
    response = await _acknowledge(db, check, before["started_at"])
    assert response.status_code == 200, response.text
    given = response.json()["data"]
    assert given["acknowledged_by"]
    (after,) = await _outages(db)
    assert after["acknowledgement"] == given
    assert {**after, "acknowledgement": None, "duration_seconds": 0} == {
        **before,
        "duration_seconds": 0,
    }


async def test_the_first_one_on_it_stays(db: AsyncSession) -> None:
    check, _ = await _down(db)
    (listed,) = await _outages(db)
    first = await _acknowledge(db, check, listed["started_at"])
    second = await _acknowledge(db, check, listed["started_at"], "editor")
    assert second.json()["data"] == first.json()["data"]
    assert await _count(db) == 1


async def test_the_next_outage_is_nobodys(db: AsyncSession) -> None:
    check, agent = await _down(db, "..xxx" + "." * 10 + "xx")
    # Given while the first of the two went on.
    first_failed = utc_now() - timedelta(seconds=20) - 12 * MINUTE
    db.add(
        OutageAcknowledgement(
            check_id=check.id,
            failed_at=first_failed - timedelta(seconds=5),
            acknowledged_at=first_failed,
            acknowledged_by="ada",
        )
    )
    await db.flush()
    newest, older = await _outages(db)
    assert (newest["state"], newest["acknowledgement"]) == ("ongoing", None)
    assert older["acknowledgement"]["acknowledged_by"] == "ada"
    # What a page drawn during the first one would send.
    stale = await _acknowledge(db, check, older["started_at"])
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"] == "OUTAGE_NOT_ONGOING"
    assert await _count(db) == 1
    assert (await _acknowledge(db, check, newest["started_at"])).status_code == 200


async def test_it_goes_with_the_outage_when_late_results_move_its_start(
    db: AsyncSession,
) -> None:
    check, agent = await _down(db, "xxx")
    (listed,) = await _outages(db)
    assert (await _acknowledge(db, check, listed["started_at"])).status_code == 200
    # Its agent was cut off, and sends what came before.
    db.add_all(
        _runs(check, agent, utc_now() - timedelta(seconds=20) - 3 * MINUTE, ".xxxx")
    )
    await db.flush()
    (moved,) = await _outages(db)
    assert moved["started_at"] < listed["started_at"]
    assert moved["acknowledgement"] is not None


async def test_an_outage_of_weeks_keeps_it(db: AsyncSession) -> None:
    """Its start is looked for no further back than a week before what is asked."""
    check, agent = await _down(db, "xxx")
    began = utc_now() - 25 * DAY
    db.add_all(
        [
            *_runs(check, agent, began, ".x", MINUTE),
            *_runs(check, agent, utc_now() - DAY / 2, "x" * 24, DAY),
        ]
    )
    db.add(
        OutageAcknowledgement(
            check_id=check.id,
            failed_at=began,
            acknowledged_at=began,
            acknowledged_by="ada",
        )
    )
    await db.flush()
    (listed,) = await _outages(db)
    assert listed["acknowledgement"]["acknowledged_by"] == "ada"
    # And one of an outage that ended since is not taken for it.
    db.add_all(_runs(check, agent, began + DAY, "."))
    await db.flush()
    (listed,) = await _outages(db)
    assert listed["acknowledgement"] is None


@pytest.mark.parametrize("shape", ["..xxx..", "....."])
async def test_what_is_over_cannot_be_taken_on(db: AsyncSession, shape: str) -> None:
    check, _ = await _down(db, shape)
    response = await _acknowledge(db, check, utc_now().isoformat())
    assert response.status_code == 409
    assert await _count(db) == 0


@pytest.mark.parametrize(
    "bad", ["0001-01-01T00:00:00+14:00", "0001-01-01T00:00:00Z", "1999-12-31T23:59:59Z"]
)
async def test_a_start_no_result_can_have_is_refused(
    db: AsyncSession, bad: str
) -> None:
    check, agent = await _down(db, "x")
    db.add_all(_runs(check, agent, utc_now() - DAY / 2, "x" * 24, DAY))
    await db.flush()
    assert (await _acknowledge(db, check, bad)).status_code == 422
    async with mcp_client((await make_mcp_token(db, "viewer", ["*"]))[1]) as mcp:
        asked = {"check_id": str(check.id), "started_at": bad}
        assert "started_at" in await mcp.refused("acknowledge_outage", asked)
    async with web_client_as(db, "viewer") as http:
        pressed = await http.post(
            f"/outages/{check.id}/acknowledgement", data={"started_at": bad}
        )
    assert pressed.status_code == 422
    assert await _count(db) == 0


async def test_a_start_from_after_every_time_is_refused(db: AsyncSession) -> None:
    check, _ = await _down(db)
    late = await _acknowledge(db, check, "9999-12-31T23:59:59-14:00")
    assert late.status_code == 409


async def test_an_outage_older_than_any_result_kept_can_be_taken_on(
    db: AsyncSession,
) -> None:
    """The notifications date it from before the oldest result there is."""
    check, agent = await _down(db, "x")
    db.add_all(_runs(check, agent, utc_now() - DAY / 2, "x" * 24, DAY))
    await db.flush()
    long_ago = (utc_now() - 100 * DAY).isoformat()
    assert (await _acknowledge(db, check, long_ago)).status_code == 200
    (listed,) = await _outages(db)
    assert listed["acknowledgement"] is not None


@pytest.mark.parametrize("asked", [24, 168])
async def test_an_outage_that_outlasts_the_results_kept_keeps_it(
    db: AsyncSession, asked: int
) -> None:
    """Down for ten days, taken on nine days ago, with results kept for seven."""
    check, agent = await _down(db, "x", interval_seconds=3600)
    db.add_all(_runs(check, agent, utc_now() - HOUR, "x" * 160, HOUR))
    for days, who in ((40, "of another"), (9, "ada")):
        then = utc_now() - days * DAY
        db.add(
            OutageAcknowledgement(
                check_id=check.id,
                failed_at=then,
                acknowledged_at=then,
                acknowledged_by=who,
            )
        )
    await db.flush()
    (listed,) = await _outages(db, asked)
    assert listed["acknowledgement"]["acknowledged_by"] == "ada"
    # Nothing says when it began, so it is dated by what is known.
    oldest = datetime.fromisoformat(listed["started_at"])
    assert oldest > utc_now() - 7 * DAY
    assert (await _withdraw(db, check, listed["started_at"])).status_code == 204
    (listed,) = await _outages(db, asked)
    assert listed["acknowledgement"] is None


async def test_it_does_not_move_to_an_outage_that_was_over(db: AsyncSession) -> None:
    """One agent's outage was over three hours ago and nobody was on it. Another's goes
    on, somebody is, and that agent is then deleted."""
    one, other = make_agent(), make_agent()
    db.add_all([one, other])
    await db.flush()
    check = make_check(
        agent_id=one.id,
        assignment_mode="replicate",
        agent_selector={"agent_ids": [one.agent_name, other.agent_name]},
    )
    db.add(check)
    await db.flush()
    now = utc_now() - timedelta(seconds=20)
    db.add_all(_runs(check, one, now, "." * 10 + "x" * 5 + "." * 180))
    db.add_all(_runs(check, other, now - timedelta(seconds=7), "." * 20 + "xxxx"))
    await db.flush()
    newest, older = await _outages(db)
    assert (await _acknowledge(db, check, newest["started_at"])).status_code == 200
    newest, _ = await _outages(db)
    assert newest["acknowledgement"] is not None
    await db.execute(delete(Agent).where(Agent.id == other.id))
    db.expire_all()
    (left,) = await _outages(db)
    assert left["started_at"] == older["started_at"]
    assert left["acknowledgement"] is None


async def test_it_stays_when_the_failure_it_names_is_deleted(db: AsyncSession) -> None:
    """Two agents find it down; the one that said so last is deleted."""
    one, other = make_agent(), make_agent()
    db.add_all([one, other])
    await db.flush()
    check = make_check(
        agent_id=one.id,
        assignment_mode="replicate",
        agent_selector={"agent_ids": [one.agent_name, other.agent_name]},
    )
    db.add(check)
    await db.flush()
    now = utc_now() - timedelta(seconds=5)
    db.add_all(_runs(check, one, now - timedelta(seconds=30), "..xxx"))
    db.add_all(_runs(check, other, now, "..xxx"))
    await db.flush()
    (listed,) = await _outages(db)
    assert (await _acknowledge(db, check, listed["started_at"])).status_code == 200
    await db.execute(delete(Agent).where(Agent.id == other.id))
    db.expire_all()
    (listed,) = await _outages(db)
    assert listed["acknowledgement"] is not None


async def test_a_stale_nobody_is_leaves_the_next_outage_alone(db: AsyncSession) -> None:
    """Over the admin API and MCP, as on the page."""
    check, agent = await _down(db, "..xxx" + "." * 10 + "xx")
    newest, older = await _outages(db)
    assert (await _acknowledge(db, check, newest["started_at"])).status_code == 200
    stale = await _withdraw(db, check, older["started_at"])
    assert (stale.status_code, stale.json()["error"]) == (409, "OUTAGE_NOT_ONGOING")
    async with mcp_client((await make_mcp_token(db, "viewer", ["*"]))[1]) as mcp:
        refused = await mcp.refused(
            "withdraw_outage_acknowledgement",
            {"check_id": str(check.id), "started_at": older["started_at"]},
        )
        unnamed = await mcp.refused(
            "withdraw_outage_acknowledgement", {"check_id": str(check.id)}
        )
    assert "is over" in refused
    assert "started_at" in unnamed
    async with admin_api(db) as api:
        path = f"checks/{check.id}/outages/acknowledgement"
        assert (await api.send("DELETE", path)).status_code == 422
    assert await _count(db) == 1
    db.add_all(_runs(check, agent, utc_now(), "."))
    await db.flush()
    over = await _withdraw(db, check, newest["started_at"])
    assert over.status_code == 409
    assert await _count(db) == 1


async def test_it_can_be_taken_back(db: AsyncSession) -> None:
    check, _ = await _down(db)
    (listed,) = await _outages(db)
    await _acknowledge(db, check, listed["started_at"])
    for _ in range(2):
        response = await _withdraw(db, check, listed["started_at"])
        assert response.status_code == 204, response.text
    (listed,) = await _outages(db)
    assert listed["acknowledgement"] is None


async def test_what_the_token_must_grant(db: AsyncSession) -> None:
    check, _ = await _down(db)
    path = f"checks/{check.id}/outages/acknowledgement"
    body = {"started_at": utc_now().isoformat()}
    for scopes, status in (
        (["checks:read"], 403),
        (["alerts:write"], 403),
        (["checks:read", "alerts:write"], 409),
    ):
        async with admin_api(db, scopes=scopes) as api:
            response = await api.send("POST", path, json=body)
            assert response.status_code == status, (scopes, response.text)
    async with admin_api(db) as api:
        missing = await api.send(
            "POST", path.replace(str(check.id), str(uuid4())), json=body
        )
        naive = await api.send("POST", path, json={"started_at": "2026-01-01T00:00:00"})
    assert (missing.status_code, naive.status_code) == (404, 422)


async def test_the_mcp_tools(db: AsyncSession) -> None:
    check, _ = await _down(db)
    async with mcp_client((await make_mcp_token(db, "viewer", ["*"]))[1]) as mcp:
        (listed,) = (await mcp.call("what_happened", {}))["outages"]
        asked = {"check_id": str(check.id), "started_at": listed["started_at"]}
        given = await mcp.call("acknowledge_outage", asked)
        (after,) = (await mcp.call("what_happened", {}))["outages"]
        assert after["acknowledgement"] == given
        await mcp.call("withdraw_outage_acknowledgement", asked)
        (after,) = (await mcp.call("what_happened", {}))["outages"]
        assert after["acknowledgement"] is None
        refused = await mcp.refused(
            "acknowledge_outage", {**asked, "started_at": "2020-01-01T00:00:00Z"}
        )
    assert "is over" in refused


# ── What it leaves alone ─────────────────────────────────────────────────────


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.mark.parametrize("acknowledged", [False, True])
async def test_reminders_and_the_recovery_go_out_all_the_same(
    db: AsyncSession, wire: Wire, acknowledged: bool
) -> None:
    scene = await make_scene(db, alert={"resend_interval_minutes": 1})
    (agent,) = scene.agents
    began = utc_now() - timedelta(seconds=90)
    await scene.report(agent, began, False)
    if acknowledged:
        (listed,) = await _outages(db)
        response = await _acknowledge(db, scene.check, listed["started_at"])
        assert response.status_code == 200, response.text
    await scene.age_log(5)
    await scene.report(agent, began + MINUTE / 2, False)
    await scene.report(agent, began + MINUTE, True)
    assert wire.told() == ["down", "down", "up"]


# ── The table ────────────────────────────────────────────────────────────────


async def test_a_deleted_check_takes_them_with_it(db: AsyncSession) -> None:
    check, _ = await _down(db)
    (listed,) = await _outages(db)
    await _acknowledge(db, check, listed["started_at"])
    await db.execute(text("DELETE FROM checks WHERE id = :id"), {"id": check.id})
    assert await _count(db) == 0


async def test_the_migration_goes_back_and_forth(db: AsyncSession) -> None:
    def run(connection: Any, step: str) -> None:
        spec = importlib.util.spec_from_file_location("rev050", REVISION)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with Operations.context(MigrationContext.configure(connection)):
            getattr(module, step)()

    async def there() -> bool:
        return (
            await db.execute(
                text("SELECT to_regclass('outage_acknowledgements') IS NOT NULL")
            )
        ).scalar_one()

    await db.run_sync(lambda s: run(s.connection(), "downgrade"))
    assert not await there()
    await db.run_sync(lambda s: run(s.connection(), "upgrade"))
    assert await there()
    check, _ = await _down(db)
    (listed,) = await _outages(db)
    assert (await _acknowledge(db, check, listed["started_at"])).status_code == 200


async def test_a_check_deleted_while_it_is_acknowledged(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    check, _ = await _down(db)
    (listed,) = await _outages(db)
    look = OutageCoreService.going_on

    async def deleted_since(*asked: Any, **named: Any) -> OutageSpan | None:
        found = await look(*asked, **named)
        await asked[0].execute(delete(Check).where(Check.id == check.id))
        return found

    monkeypatch.setattr(OutageCoreService, "going_on", deleted_since)
    response = await _acknowledge(db, check, listed["started_at"])
    assert response.status_code == 404
    assert await _count(db) == 0
