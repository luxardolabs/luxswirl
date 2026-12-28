"""A heartbeat says what the agent logged of errors and warnings since the last one
the server took, and how much memory its container holds."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from app.agent.error_counts import ErrorCounts
from app.agent.heartbeat import HeartbeatSender
from app.checks import _process_limit
from app.checks._process_limit import memory

pytestmark = pytest.mark.unit

log = logging.getLogger("luxswirl.agent.anything")


@pytest.fixture
def counts() -> Iterator[ErrorCounts]:
    counted = ErrorCounts()
    counted.watch()
    counted.watch()
    yield counted
    counted.leave()


def _said(counts: ErrorCounts) -> tuple[object, ...]:
    return tuple(counts.since_told(counts.now()).values())


def test_what_is_logged_is_said_until_the_server_took_it(counts: ErrorCounts) -> None:
    assert _said(counts) == (0, 0, None)
    log.warning("slow")
    log.error("Report failed: %s", "no route")
    first = counts.now()
    assert _said(counts) == (1, 1, "Report failed: no route")
    # Not taken: said again, with what was logged since.
    log.error("Report failed again")
    assert _said(counts) == (2, 1, "Report failed again")

    counts.told(first)
    assert _said(counts) == (1, 0, "Report failed again")
    counts.told(counts.now())
    assert _said(counts) == (0, 0, None)


def test_an_errors_text_carries_no_credential(counts: ErrorCounts) -> None:
    log.error("Could not log in to mysql://monitor:hunter2@db/app")
    log.error("x" * 5000)
    long = counts.now().last_error
    assert long is not None
    assert len(long) == 1000

    log.error("Could not log in to mysql://monitor:hunter2@db/app")
    said = counts.now().last_error
    assert said is not None
    assert "hunter2" not in said


def test_an_errors_text_is_one_the_server_takes(counts: ErrorCounts) -> None:
    """A target's answer quoted in it can hold what no column stores, and a heartbeat
    refused for it would be refused again and again: the agent would read as dead."""
    odd = ("a\x00b\ud800c",)
    # Straight to the counter: pytest's own report cannot carry the text.
    counts.handle(log.makeRecord("n", logging.ERROR, "f", 1, "Bad: %s", odd, None))
    assert ascii(counts.now().last_error) == ascii("Bad: a\ufffdb\ufffdc")


def test_a_message_that_cannot_be_written_is_counted(counts: ErrorCounts) -> None:
    logging.raiseExceptions = False
    try:
        counts.handle(log.makeRecord("n", logging.ERROR, "f", 1, "%d", ("x",), None))
    finally:
        logging.raiseExceptions = True
    assert _said(counts) == (1, 0, None)


def test_other_libraries_are_not_counted(counts: ErrorCounts) -> None:
    logging.getLogger("httpx").error("theirs")
    assert _said(counts) == (0, 0, None)


def test_the_containers_memory_is_what_it_cannot_give_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = tmp_path / "self"
    own.write_text("0::/\n")
    monkeypatch.setattr(_process_limit, "_OWN_CGROUP", own)
    monkeypatch.setattr(_process_limit, "_CGROUPS", tmp_path)
    assert memory() is None

    mib = 1024 * 1024
    (tmp_path / "memory.current").write_text(f"{900 * mib}\n")
    (tmp_path / "memory.stat").write_text(f"anon 1\ninactive_file {300 * mib}\n")
    (tmp_path / "memory.max").write_text(f"{1024 * mib}\n")
    assert HeartbeatSender._container_memory() == {
        "container_memory_mb": 600,
        "container_memory_limit_mb": 1024,
    }

    (tmp_path / "memory.max").write_text("max\n")
    assert HeartbeatSender._container_memory() == {}
