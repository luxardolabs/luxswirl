"""TimescaleDB's own jobs on LuxSwirl's tables: told of when they keep failing."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core import pass_beats
from app.crud.timescale_update_crud import TimescaleUpdateCRUD, TimescaleVersions
from app.models.enum_model import PlatformProblemKind, UserRole
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.timescale_policy_core_service import (
    COMPRESSION,
    REFRESH,
    RETENTION,
    TimescalePolicyCoreService,
)
from fixtures.alert_scene import Wire, open_wire
from fixtures.platform import Platform, make_platform, platform_alert
from fixtures.web_client import web_client_as
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MAIL = "mail.example.test"
PORTAL = 'cannot drop portal "" while it is being set up'


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def _no_loops() -> Iterator[None]:
    pass_beats.forget()
    yield
    pass_beats.forget()


async def _job(db: AsyncSession, proc: str, relation: str) -> int:
    job = await db.scalar(
        text(
            """
            SELECT j.job_id FROM timescaledb_information.jobs j
            LEFT JOIN timescaledb_information.continuous_aggregates a
              ON a.materialization_hypertable_name = j.hypertable_name
            WHERE j.proc_name = :proc
              AND COALESCE(a.view_name, j.hypertable_name) = :relation
            """
        ),
        {"proc": proc, "relation": relation},
    )
    assert job is not None
    return int(job)


async def _succeeds(db: AsyncSession, proc: str, relation: str) -> None:
    """As TimescaleDB records a run that went well."""
    await db.execute(
        text(
            """
            INSERT INTO _timescaledb_internal.bgw_job_stat
            VALUES (:job, clock_timestamp(), clock_timestamp(),
                    now() + interval '1 day', clock_timestamp(), true,
                    1, '0', '0', 1, 0, 0, 0, 0)
            ON CONFLICT (job_id) DO UPDATE
            SET last_successful_finish = clock_timestamp(), last_run_success = true
            """
        ),
        {"job": await _job(db, proc, relation)},
    )


async def _fails(
    db: AsyncSession,
    proc: str,
    relation: str,
    times: int = 1,
    why: str = PORTAL,
    code: str = "24000",
    ago: timedelta = timedelta(),
) -> None:
    """As it records `times` that went wrong, `ago`."""
    job = await _job(db, proc, relation)
    for _ in range(times):
        await db.execute(
            text(
                """
                INSERT INTO _timescaledb_internal.bgw_job_stat_history
                    (job_id, pid, execution_start, execution_finish, succeeded, data)
                VALUES (:job, 1, clock_timestamp() - CAST(:ago AS interval),
                        clock_timestamp(), false,
                        jsonb_build_object('job', jsonb_build_object('proc_name',
                            CAST(:proc AS text)), 'error_data', jsonb_build_object(
                            'message', CAST(:why AS text), 'sqlerrcode', CAST(:code AS text))))
                """
            ),
            {"job": job, "proc": proc, "why": why, "code": code, "ago": ago},
        )
    await db.execute(
        text(
            """
            INSERT INTO _timescaledb_internal.bgw_job_stat
            VALUES (:job, clock_timestamp(), clock_timestamp(),
                    now() + interval '1 day', '-infinity', false,
                    1, '0', '0', 0, 1, 0, 1, 0)
            ON CONFLICT (job_id) DO UPDATE
            SET last_run_success = false,
                total_failures = bgw_job_stat.total_failures + 1
            """
        ),
        {"job": job},
    )


@pytest.fixture
def _versions(monkeypatch: pytest.MonkeyPatch) -> None:
    async def versions(db: AsyncSession) -> TimescaleVersions:
        return TimescaleVersions("2.22.1", "2.32.3", False)

    monkeypatch.setattr(TimescaleUpdateCRUD, "versions", versions)


async def _policies(platform: Platform) -> list[tuple[str, bool]]:
    return [
        (finding.detail, finding.in_between)
        for finding in await PlatformHealthCoreService.findings(
            platform.db, platform.now
        )
        if finding.kind is PlatformProblemKind.JOB_FAILING
    ]


async def test_policies_that_keep_failing_are_one_problem_told_once_and_ended(
    db: AsyncSession, wire: Wire, _versions: None
) -> None:
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    both = ((RETENTION, "check_results"), (COMPRESSION, "check_results"))
    for policy in both:
        await _succeeds(db, *policy)
        await _fails(db, *policy, times=2)
    await platform.watch(1)
    assert wire.told() == []
    assert await AlertingHealthCoreService.problems(db, platform.now) == []

    for policy in both:
        await _fails(db, *policy)
    await platform.watch(1)
    await platform.watch(1)
    assert wire.told() == ["down"]
    detail = (await platform.problem()).detail
    assert (
        "Old check results may not be deleted; check results may not be compr" in detail
    )
    assert "Failed 3 times in a row" in detail
    assert "still 2.22.1, and its server has 2.32.3: run ./setup.sh" in detail
    assert PORTAL not in detail

    fleet = await InsightCoreService.fleet_health(db)
    alerting = await AlertingHealthCoreService.read(db, UserRole.VIEWER)
    assert not fleet.healthy
    for answer in (fleet, alerting):
        assert "Old check results may not be deleted" in answer.model_dump_json()

    for policy in both:
        await _succeeds(db, *policy)
    assert await AlertingHealthCoreService.problems(db, platform.now) == []
    await platform.watch(1)
    await platform.watch(31)
    assert wire.told() == ["down", "up"]


async def test_failures_with_a_success_between_are_no_news(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    for _ in range(4):
        await _fails(db, REFRESH, "check_results_hourly", times=2)
        await _succeeds(db, REFRESH, "check_results_hourly")
    assert await _policies(platform) == []
    await _fails(db, REFRESH, "check_results_hourly")
    ((_, in_between),) = await _policies(platform)
    assert in_between


async def test_an_aggregate_is_named_and_another_cause_points_to_the_log(
    db: AsyncSession,
) -> None:
    platform = await make_platform(db)
    await _fails(db, REFRESH, "check_results_hourly", times=3)
    await _fails(db, RETENTION, "check_results_daily", times=2)
    ((detail, in_between),) = await _policies(platform)
    assert detail.startswith("The hourly figures may not be up to date. Failed 3")
    assert "docker compose logs timescaledb" in detail
    assert "setup.sh" not in detail
    assert not in_between


async def test_one_that_waits_for_a_backup_to_end_is_told_of_once_no_backup_lasts_as_long(
    db: AsyncSession,
) -> None:
    platform = await make_platform(db)
    why, code = "canceling statement due to lock timeout", "55P03"
    await _fails(db, RETENTION, "check_artifacts", times=5, why=why, code=code)
    ((_, in_between),) = await _policies(platform)
    assert in_between
    long_ago = timedelta(hours=4)
    await _fails(db, RETENTION, "check_artifacts", why=why, code=code, ago=long_ago)
    ((detail, in_between),) = await _policies(platform)
    assert not in_between
    assert detail.startswith("Old artifacts may not be deleted. The disk can fill up")


async def test_a_policy_switched_off_is_no_problem(db: AsyncSession) -> None:
    platform = await make_platform(db)
    await _fails(db, RETENTION, "agent_metrics", times=5)
    assert await _policies(platform)
    await db.execute(
        text("SELECT alter_job(:job, scheduled => false)"),
        {"job": await _job(db, RETENTION, "agent_metrics")},
    )
    assert await _policies(platform) == []


@pytest.mark.parametrize(
    "takes_away",
    [
        "REVOKE USAGE ON SCHEMA timescaledb_information FROM PUBLIC",
        "REVOKE SELECT ON timescaledb_information.job_errors FROM PUBLIC",
    ],
    ids=["schema", "view"],
)
async def test_views_the_role_may_not_read_cost_nothing(
    db: AsyncSession, takes_away: str
) -> None:
    await _fails(db, RETENTION, "check_results", times=3)
    await db.execute(text(takes_away))
    await db.execute(text("CREATE ROLE policy_reader"))
    await db.execute(text("SET LOCAL ROLE policy_reader"))
    assert await TimescalePolicyCoreService.trouble(db) is None
    await db.execute(text("RESET ROLE"))


async def test_a_timescaledb_without_such_a_view_costs_nothing(
    db: AsyncSession,
) -> None:
    await _fails(db, RETENTION, "check_results", times=3)
    assert await TimescalePolicyCoreService.trouble(db) is not None
    view = "VIEW timescaledb_information.job_errors"
    await db.execute(text(f"ALTER EXTENSION timescaledb DROP {view}"))
    await db.execute(text(f"DROP {view}"))
    assert await TimescalePolicyCoreService.trouble(db) is None


async def test_database_health_shows_each_and_its_error(
    db: AsyncSession, _versions: None
) -> None:
    await _fails(db, RETENTION, "check_results", times=2)
    async with web_client_as(db, "admin") as web:
        assert "Policies That Fail" not in (await web.get("/database-health")).text
        await _fails(
            db, RETENTION, "check_results", why="no such host postgres://a:hunter2@b"
        )
        for path in ("/database-health", "/database-health/refresh"):
            page = (await web.get(path)).text
            assert "Policies That Fail" in page
            assert "Old check results may not be deleted" in page
            assert "run ./setup.sh" in page
            assert "Delete old rows" in page
            assert "no such host" in page
            assert "hunter2" not in page
