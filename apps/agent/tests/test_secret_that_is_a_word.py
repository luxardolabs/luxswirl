"""The mask leaves alone what the agent itself writes in a result."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks._secrets import GivenSecrets
from app.checks.postgres import PostgreSQLCheck


@pytest.mark.parametrize("value", ["another-1", "postgres"], ids=["control", "default"])
async def test_a_result_names_its_type_whatever_the_password_is(value: str) -> None:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    executor = CheckExecutor(
        config={"agent_id": "a"},
        metrics=dict.fromkeys(
            (
                "checks_executed",
                "checks_succeeded",
                "checks_failed",
                "result_queue_max_size",
            ),
            0,
        ),
        check_stats={
            "db": {"successes": 0, "failures": 0, "total_runs": 0, "total_latency": 0}
        },
        semaphore=CheckSlots(1),
        result_queue=queue,
        last_state={},
        run_id="r",
    )
    await executor.run_check(
        PostgreSQLCheck(
            {
                "check_id": str(uuid4()),
                "name": "db",
                "check_type": "postgres",
                "target": "db",
                "connection_string": "postgresql://u:{{secret:db}}@127.0.0.1:1/app?sslmode=disable",
                "timeout": 3,
                "secrets": GivenSecrets(
                    [
                        {
                            "name": "db",
                            "value": value,
                            "origins": ["postgresql://127.0.0.1:1"],
                            "allow_unverified_tls": True,
                        }
                    ]
                ),
            }
        )
    )
    result = queue.get_nowait()
    assert result["error"].startswith("Cannot connect")
    assert result["check_type"] == "postgres"
    assert "postgres" in result["metrics"]
