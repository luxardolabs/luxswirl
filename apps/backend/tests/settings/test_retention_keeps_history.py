"""History outlives the results it was made from, whatever retention is set to.

The hourly and daily aggregates are kept longer than the check results. A
TimescaleDB refresh deletes every bucket whose results are gone, so no refresh,
the maintenance cycle's or a policy's, may cover a span retention has dropped:
now, or after retention was lowered or raised. A result that arrives late is
still counted while the results around it are there. Run on real hypertables,
each policy run by hand as TimescaleDB's scheduler runs it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.datetime_utils import utc_now
from app.core.exceptions import ValidationException
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.database_maintenance_crud import DatabaseMaintenanceCRUD
from app.crud.setting_crud import SettingCRUD
from app.crud.timescale_crud import TimescaleCRUD
from app.db.database import init_timescale
from app.models.check_artifact_model import CheckArtifact
from app.models.enum_model import CheckArtifactType
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
    daily_window,
    hourly_window,
)
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.timescale_core_service import TimescaleCoreService
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

RESULTS_DAYS = "database.retention_days"
HOURLY_DAYS = "database.hourly_aggregate_retention_days"
ARTIFACT_DAYS = "database.artifacts_retention_days"
HOURLY = "check_results_hourly"
DAILY = "check_results_daily"
NINETY_DAYS = 90 * 24


# ── What a policy's window covers ───────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize("days", [1, 2, 3, 6, 7, 8, 30, 31, 90, 3650])
def test_no_policy_window_reaches_a_dropped_day(days: int) -> None:
    """At any hour, a day retention has dropped (one that ended `days` ago) is
    outside both windows, and the last whole day is inside the daily one."""
    kept = timedelta(days=days)
    midnight = datetime(2026, 5, 10, tzinfo=UTC)
    for hour in range(1, 24):
        now = midnight + timedelta(hours=hour, minutes=30)
        # Days are dropped whole, once they ended `kept` ago.
        first_kept_day = midnight - kept
        hourly_from = now - hourly_window(kept)[0]
        start, end = daily_window(kept)
        daily_from = now - start
        first_whole_day = daily_from.replace(hour=0, minute=0) + timedelta(days=1)

        assert hourly_from >= first_kept_day
        assert first_whole_day >= first_kept_day
        assert first_whole_day + timedelta(days=1) <= now - end


# ── On a real database ──────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def seeded(worker_db):
    async with worker_db() as s:
        await SettingsCoreService.ensure_default_settings(s)
        await s.commit()
    return worker_db


@pytest_asyncio.fixture
async def autocommit() -> AsyncIterator[AsyncEngine]:
    """Runs a policy outside a transaction; every policy is rebuilt after."""
    engine = create_async_engine(WORKER_DATABASE_URL, isolation_level="AUTOCOMMIT")
    yield engine
    async with engine.connect() as c:
        for relation in ("check_results", "check_artifacts", HOURLY, DAILY):
            await c.execute(
                text("SELECT remove_retention_policy(CAST(:r AS regclass), true)"),
                {"r": relation},
            )
        for aggregate in (HOURLY, DAILY):
            await c.execute(
                text(
                    "SELECT remove_continuous_aggregate_policy("
                    "CAST(:r AS regclass), true)"
                ),
                {"r": aggregate},
            )
    await engine.dispose()
    plain = create_async_engine(WORKER_DATABASE_URL)
    await init_timescale(plain)
    await plain.dispose()


async def _run_policy(engine: AsyncEngine, relation: str, proc: str) -> None:
    async with engine.connect() as c:
        job_id = (
            await c.execute(
                text(
                    "SELECT job_id FROM timescaledb_information.jobs "
                    "WHERE proc_name = :p AND hypertable_name = :r"
                ),
                {"p": proc, "r": relation},
            )
        ).scalar_one()
        await c.execute(text("CALL run_job(:job)"), {"job": job_id})


async def _drop_old(engine: AsyncEngine, relation: str) -> None:
    await _run_policy(engine, relation, "policy_retention")


async def _refresh_every_way(engine: AsyncEngine) -> None:
    for aggregate in (HOURLY, DAILY):
        await _run_policy(engine, aggregate, "policy_refresh_continuous_aggregate")
    report = await DatabaseMaintenanceCoreService.run_cycle()
    assert report.failures == []
    for aggregate in (HOURLY, DAILY):
        await _run_policy(engine, aggregate, "policy_refresh_continuous_aggregate")


async def _set(maker, key: str, value: int) -> None:
    async with maker() as s:
        await SettingsCoreService.set_setting(s, key, value)
        await s.commit()


async def _start(maker) -> None:
    """What a server's start does with the retention settings."""
    async with maker() as s:
        await SettingsCoreService.ensure_default_settings(s)
        await SettingsCoreService.apply_retention_settings(s)
        await s.commit()


async def _check(maker) -> tuple[UUID, UUID]:
    async with maker() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.commit()
        return check.id, agent.id


async def _report(maker, ids: tuple[UUID, UUID], *aged: tuple[float, bool]) -> None:
    """Results `days` old, on the hour's 30th minute."""
    now = utc_now().replace(minute=30, second=0, microsecond=0)
    async with maker() as s:
        s.add_all(
            make_check_result(
                check_id=ids[0],
                agent_id=ids[1],
                timestamp=now - timedelta(days=days),
                success=ok,
            )
            for days, ok in aged
        )
        await s.commit()


async def _history(maker, check_id: UUID) -> dict[str, dict[int, int]]:
    """How many results each aggregate holds, by whole days ago."""
    today = utc_now().date()
    out: dict[str, dict[int, int]] = {}
    async with maker() as s:
        for name in (HOURLY, DAILY):
            rows = await s.execute(
                text(f"SELECT bucket, check_count FROM {name} WHERE check_id = :c"),
                {"c": check_id},
            )
            counts: dict[int, int] = {}
            for bucket, count in rows:
                age = (today - bucket.date()).days
                counts[age] = counts.get(age, 0) + count
            out[name] = counts
    return out


async def _uptime(maker, check_id: UUID) -> tuple[int, int]:
    async with maker() as s:
        counts = await CheckResultCRUD.get_uptime_counts_bulk(
            s, [check_id], [NINETY_DAYS]
        )
    total, ok = counts[check_id][NINETY_DAYS]
    return total, ok


async def _materialize_all() -> None:
    """Both aggregates as an install that ran all along holds them."""
    for aggregate in (HOURLY, DAILY):
        await DatabaseMaintenanceCRUD.refresh_continuous_aggregate(aggregate)


@pytest.mark.integration
@pytest.mark.parametrize("days", [7, 30, 90])
async def test_history_outlives_the_results_at_any_retention(
    seeded, autocommit: AsyncEngine, days: int
) -> None:
    ids = await _check(seeded)
    old = days + 15
    await _report(seeded, ids, (old, False), (days + 2, True), (3, True))
    await _materialize_all()
    await _start(seeded)
    await _set(seeded, RESULTS_DAYS, days)
    before = await _history(seeded, ids[0])
    uptime = await _uptime(seeded, ids[0])
    assert before[HOURLY] == before[DAILY] == {old: 1, days + 2: 1, 3: 1}

    await _drop_old(autocommit, "check_results")
    async with seeded() as s:
        left = await TimescaleCRUD.get_oldest_results_chunk_start(s)
    assert left is not None and left > utc_now() - timedelta(days=days), "control"
    await _refresh_every_way(autocommit)

    assert await _history(seeded, ids[0]) == before
    assert await _uptime(seeded, ids[0]) == uptime


@pytest.mark.integration
@pytest.mark.parametrize("days", [7, 30, 90])
async def test_a_late_result_is_counted_while_its_day_is_kept(
    seeded, autocommit: AsyncEngine, days: int
) -> None:
    ids = await _check(seeded)
    late = days - 1
    await _report(seeded, ids, (days + 15, True), (late, True), (3, True))
    await _materialize_all()
    await _set(seeded, RESULTS_DAYS, days)
    await _drop_old(autocommit, "check_results")

    # The hour before the one already counted, delivered now.
    await _report(seeded, ids, (late - 1 / 24, False))
    await DatabaseMaintenanceCoreService.run_cycle()

    history = await _history(seeded, ids[0])
    for aggregate in (HOURLY, DAILY):
        assert sum(history[aggregate].values()) == 4, history
        assert history[aggregate][days + 15] == 1


@pytest.mark.integration
async def test_raising_retention_does_not_reach_what_the_shorter_one_dropped(
    seeded, autocommit: AsyncEngine
) -> None:
    """At 90 days again, days 8 to 30 are still gone: a refresh of them, or of a
    late result among them, would leave the day that one result."""
    ids = await _check(seeded)
    await _report(seeded, ids, (45, True), (15, True), (15.1, True), (3, True))
    await _materialize_all()
    await _set(seeded, RESULTS_DAYS, 7)
    before = await _history(seeded, ids[0])
    await _drop_old(autocommit, "check_results")

    await _set(seeded, RESULTS_DAYS, 90)
    await _report(seeded, ids, (15.05, False))
    await _refresh_every_way(autocommit)
    await _start(seeded)
    await _refresh_every_way(autocommit)

    assert await _history(seeded, ids[0]) == before


@pytest.mark.integration
async def test_an_upgrade_after_a_raise_keeps_what_is_left(
    seeded, autocommit: AsyncEngine
) -> None:
    """Raised from 7 days to 90 before anything recorded it: the first start takes
    only the results there are as whole, even once a late one lands before them."""
    ids = await _check(seeded)
    await _report(seeded, ids, (15, True), (15.1, True), (3, True))
    await _materialize_all()
    before = await _history(seeded, ids[0])
    async with autocommit.connect() as c:
        await c.execute(
            text("SELECT drop_chunks('check_results', older_than => INTERVAL '7 days')")
        )

    await _start(seeded)
    await _report(seeded, ids, (15.05, False))
    await _refresh_every_way(autocommit)

    assert await _history(seeded, ids[0]) == before


@pytest.mark.integration
async def test_the_windows_grow_back_after_a_raise(
    seeded, autocommit: AsyncEngine
) -> None:
    async def windows() -> list[timedelta | None]:
        async with seeded() as s:
            found = [
                await TimescaleCRUD.get_refresh_policy(s, a) for a in (HOURLY, DAILY)
            ]
        return [p.start_offset if p else None for p in found]

    await _start(seeded)
    assert await windows() == [timedelta(days=7), timedelta(days=30)]
    await _set(seeded, RESULTS_DAYS, 7)
    lowered = await windows()
    await _set(seeded, RESULTS_DAYS, 90)
    raised = await windows()
    async with seeded() as s:
        row = await SettingCRUD.get_by_key(s, "database.results_dropped_before")
        assert row is not None
        row.set_typed_value((utc_now() - timedelta(days=40)).isoformat())
        await s.commit()
    await DatabaseMaintenanceCoreService.run_cycle()

    assert (
        lowered == raised == [timedelta(days=6, hours=18), timedelta(days=7, hours=18)]
    )
    assert await windows() == [timedelta(days=7), timedelta(days=30)]


@pytest.mark.integration
async def test_a_changed_retention_waits_for_running_refreshes(
    seeded, autocommit: AsyncEngine
) -> None:
    await _set(seeded, RESULTS_DAYS, 7)

    async with seeded() as s:
        first_run = (
            await s.execute(
                text(
                    "SELECT initial_start - now() FROM timescaledb_information.jobs "
                    "WHERE proc_name = 'policy_retention' "
                    "AND hypertable_name = 'check_results'"
                )
            )
        ).scalar_one()
    assert timedelta(hours=5) < first_run <= timedelta(hours=6)


@pytest.mark.integration
async def test_servers_starting_together_agree(seeded, autocommit: AsyncEngine) -> None:
    await _report(seeded, await _check(seeded), (3, True))

    await asyncio.gather(*(_start(seeded) for _ in range(4)))

    async with seeded() as s:
        policy = await TimescaleCRUD.get_refresh_policy(s, DAILY)
        whole_from = await AggregateRefreshCoreService.results_whole_from(s)
        listed = {row.key for row in await SettingsCoreService.list_settings(s)}
    assert policy is not None
    assert whole_from.date() == (utc_now() - timedelta(days=3)).date()
    assert "database.results_dropped_before" not in listed


# ── An hourly retention shorter than the uptime window ──────────────────────


async def _install_at_thirty_days(maker, engine: AsyncEngine) -> UUID:
    """An install set to keep hourly rows 30 days when that was allowed, whose
    policy has run; its results are kept 90."""
    ids = await _check(maker)
    await _report(maker, ids, (45, False), (44, True), (5, True))
    await _materialize_all()
    async with maker() as s:
        row = await SettingCRUD.get_by_key(s, HOURLY_DAYS)
        assert row is not None
        row.set_typed_value(30)
        row.validation = {"min": 30, "max": 1825}
        await TimescaleCoreService.update_retention_policy(s, HOURLY, 30)
        await s.commit()
    await _drop_old(engine, HOURLY)
    assert set((await _history(maker, ids[0]))[HOURLY]) == {5}, "control"
    return ids[0]


@pytest.mark.integration
async def test_ninety_day_uptime_is_right_on_an_install_set_below_it(
    seeded, autocommit: AsyncEngine
) -> None:
    check_id = await _install_at_thirty_days(seeded, autocommit)

    assert await _uptime(seeded, check_id) == (3, 2), "read from the results"

    await _start(seeded)
    assert await DatabaseMaintenanceCoreService.rebuild_hourly_gaps() == 1
    assert await DatabaseMaintenanceCoreService.rebuild_hourly_gaps() == 0

    assert (await _history(seeded, check_id))[HOURLY] == {45: 1, 44: 1, 5: 1}
    assert await _uptime(seeded, check_id) == (3, 2)
    async with seeded() as s:
        assert await SettingsCoreService.get_setting(s, HOURLY_DAYS) == 30, "kept"
        policy = await TimescaleCRUD.get_retention_in_force(s, HOURLY)
        assert policy is not None
        assert policy.now - policy.cutoff == timedelta(days=90)


@pytest.mark.integration
async def test_an_hourly_retention_under_ninety_days_is_refused(
    seeded, autocommit: AsyncEngine
) -> None:
    """Also where the setting's row was stored with the old rule."""
    await _install_at_thirty_days(seeded, autocommit)
    await _start(seeded)

    with pytest.raises(ValidationException, match="minimum 90"):
        await _set(seeded, HOURLY_DAYS, 89)
    await _set(seeded, HOURLY_DAYS, 91)


# ── Artifacts ───────────────────────────────────────────────────────────────


async def _artifact(maker, days: int) -> None:
    ids = await _check(maker)
    at = utc_now() - timedelta(days=days)
    async with maker() as s:
        s.add(
            CheckArtifact(
                id=uuid4(),
                created_at=at,
                check_id=ids[0],
                check_result_id=uuid4(),
                check_result_timestamp=at,
                artifact_type=CheckArtifactType.SCREENSHOT,
                content_type="image/png",
                filename="s.png",
                size_bytes=1,
                data=b"x",
            )
        )
        await s.commit()


async def _artifacts(maker) -> int:
    async with maker() as s:
        return (
            await s.execute(select(func.count()).select_from(CheckArtifact))
        ).scalar_one()


@pytest.mark.integration
async def test_an_artifact_is_kept_as_long_as_its_setting_says(
    seeded, autocommit: AsyncEngine
) -> None:
    await _set(seeded, ARTIFACT_DAYS, 60)
    await _artifact(seeded, 45)
    await _artifact(seeded, 75)

    await _drop_old(autocommit, "check_artifacts")

    assert await _artifacts(seeded) == 1


@pytest.mark.integration
async def test_a_start_replaces_the_fixed_artifact_policy_with_the_setting(
    seeded, autocommit: AsyncEngine
) -> None:
    """An existing database: the setting says 365 days, the policy a fixed 30."""
    async with seeded() as s:
        await SettingsCoreService.update_setting(s, ARTIFACT_DAYS, 365)
        await s.commit()
    await _start(seeded)
    await _artifact(seeded, 45)

    await _drop_old(autocommit, "check_artifacts")

    assert await _artifacts(seeded) == 1
