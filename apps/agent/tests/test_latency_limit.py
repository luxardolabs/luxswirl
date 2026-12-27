"""A run slower than its check's `latency_fail_ms` is a failure like any other: with a
kind and a message of its own, retried as one, and carrying what it measured."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks.base import BaseCheck
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_LATENCY_LIMIT

pytestmark = pytest.mark.unit


class _Timed(BaseCheck):
    """Each run() passes with the next latency; None is one that fails."""

    def validate_config(self, config: dict[str, Any]) -> None:
        self.latencies: list[Any] = list(config["latencies"])

    async def run(self) -> dict[str, Any]:
        latency = self.latencies.pop(0)
        return self.create_result(
            success=latency is not None,
            latency_ms=latency,
            error=None if latency is not None else "refused",
            metrics={"http": {"status": 200}},
        )


async def _run(latencies: list[Any], **config: Any) -> dict[str, Any]:
    check = _Timed(
        {
            "check_id": "00000000-0000-0000-0000-000000000001",
            "name": "c1",
            "check_type": "http",
            "target": "https://example.test",
            "interval": 60,
            "timeout": 1,
            "retry_attempts": 0,
            "retry_interval": 0.01,
            "latencies": latencies,
            **config,
        }
    )
    executor = CheckExecutor(
        config={"agent_id": "a1"},
        metrics=defaultdict(int),
        check_stats=defaultdict(lambda: defaultdict(int)),
        semaphore=CheckSlots(5),
        result_queue=asyncio.Queue(),
        last_state={},
        run_id="r1",
    )
    await executor.run_check(check)
    return executor.result_queue.get_nowait()


async def test_a_run_over_the_limit_fails_and_says_by_how_much() -> None:
    result = await _run([812.4], latency_fail_ms=500)

    assert result["success"] is False
    assert result["error"] == "Answered in 812.4 ms, over its limit of 500 ms"
    assert (result["error_type"], result["error_kind"]) == (
        "timeout_error",
        "latency_limit",
    )
    assert result["latency_ms"] == 812.4
    assert result["metrics"]["http"] == {"status": 200}


@pytest.mark.parametrize("limit", [812.4, 5000, None, 0, "500"])
async def test_a_run_within_its_limit_or_with_none_passes(limit: object) -> None:
    result = await _run([812.4], latency_fail_ms=limit)

    assert result["success"] is True
    assert "error_kind" not in result or result["error_kind"] is None


async def test_a_slow_run_is_tried_again() -> None:
    result = await _run([900.0, 40.0], latency_fail_ms=500, retry_attempts=2)

    assert (result["success"], result["latency_ms"]) == (True, 40.0)
    assert result["metrics"]["attempts"] == 2


async def test_a_failure_keeps_its_own_word() -> None:
    result = await _run([None], latency_fail_ms=1)

    assert result["error"] == "refused"


def test_the_agent_says_it_can() -> None:
    assert FEATURE_LATENCY_LIMIT in AGENT_FEATURES
