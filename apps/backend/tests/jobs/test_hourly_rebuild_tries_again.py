"""The rebuild of the hourly aggregate at a start gives way to TimescaleDB's own refresh of
it and tries again, and leaves any other error to the next maintenance cycle."""

import asyncio
import logging

import pytest
from app.background import database_maintenance
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from sqlalchemy.exc import DBAPIError


class _Refused(Exception):
    """What the driver raises, known by its code."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__("could not refresh continuous aggregate")
        self.sqlstate = sqlstate


async def _tries(monkeypatch: pytest.MonkeyPatch, sqlstate: str, refused: int) -> int:
    """How often a start tries when its first `refused` tries fail so."""
    tries = 0

    async def rebuild() -> int:
        nonlocal tries
        tries += 1
        if tries <= refused:
            raise DBAPIError("CALL refresh", None, _Refused(sqlstate))
        return 1

    monkeypatch.setattr(DatabaseMaintenanceCoreService, "rebuild_hourly_gaps", rebuild)
    monkeypatch.setattr(database_maintenance, "_BETWEEN_TRIES_SECONDS", 0.0)
    task = database_maintenance.start_hourly_rebuild_task()
    await asyncio.wait_for(task, 10)
    await database_maintenance.stop_hourly_rebuild_task()
    return tries


async def test_a_refresh_that_runs_already_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        assert await _tries(monkeypatch, "55P03", refused=3) == 4
    assert not caplog.records


async def test_one_that_never_ends_is_left_to_the_next_cycle_and_said(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        tries = await _tries(monkeypatch, "55P03", refused=1000)
    assert tries == database_maintenance._TRIES
    assert len(caplog.records) == 1


async def test_another_error_is_not_tried_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        assert await _tries(monkeypatch, "42P01", refused=1000) == 1
    assert len(caplog.records) == 1
