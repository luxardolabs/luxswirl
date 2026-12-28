"""Shared fixtures for the agent's tests."""

import time
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from app.agent import http_client
from app.agent import registration as registration_module
from app.checks import _answer_process, _lookups


@pytest.fixture(autouse=True)
def lookups_drained() -> Iterator[None]:
    """Each test starts with no check lookup in flight.

    A lookup running for a host is shared by whoever asks for it, from any event
    loop, so a slow one an earlier test left running would answer this test's
    lookup of the same host.
    """
    deadline = time.monotonic() + 30
    while _lookups._in_flight and time.monotonic() < deadline:
        time.sleep(0.05)
    yield


@pytest.fixture(autouse=True)
def own_check_clients() -> None:
    """Each test starts with no shared client for check targets.

    One an earlier test opened keeps the certificates it trusted and the event loop
    it ran on, whatever this test sets up.
    """
    http_client._check_clients.clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The registration backoff's monotonic clock, set by the test."""
    now = [1000.0]
    monkeypatch.setattr(registration_module, "_monotonic", lambda: now[0])
    return now


@pytest_asyncio.fixture
async def closing() -> AsyncIterator[None]:
    """Close the agent's shared HTTP clients and answer processes after the test."""
    yield
    await http_client.aclose_all()
    await _answer_process.aclose_all()
