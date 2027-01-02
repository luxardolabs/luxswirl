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


async def _start(
    monkeypatch: pytest.MonkeyPatch, sqlstate: str, refused: int
) -> tuple[int, float]:
    """How often a start tries when its first `refused` tries fail so, and the seconds
    it waits between them, which pass at once."""
    tries, waited = 0, 0.0
    sleep = asyncio.sleep

    async def rebuild() -> int:
        nonlocal tries
        tries += 1
        if tries <= refused:
            raise DBAPIError("CALL refresh", None, _Refused(sqlstate))
        return 1

    async def at_once(seconds: float) -> None:
        nonlocal waited
        waited += seconds
        await sleep(0)

    monkeypatch.setattr(DatabaseMaintenanceCoreService, "rebuild_hourly_gaps", rebuild)
    monkeypatch.setattr(asyncio, "sleep", at_once)
    await database_maintenance.start_hourly_rebuild_task()
    await database_maintenance.stop_hourly_rebuild_task()
    return tries, waited


async def test_a_refresh_that_runs_already_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        tries, waited = await _start(monkeypatch, "55P03", refused=3)
    assert tries == 4
    assert waited > 0
    assert not caplog.records


async def test_one_that_never_ends_is_left_to_the_next_cycle_and_said(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        _, waited = await _start(monkeypatch, "55P03", refused=1000)
    assert waited == 600
    assert len(caplog.records) == 1


async def test_another_error_is_not_tried_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        assert await _start(monkeypatch, "42P01", refused=1000) == (1, 0)
    assert len(caplog.records) == 1
