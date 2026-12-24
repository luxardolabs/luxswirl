"""What a target said can hold text no request can carry (a lone surrogate) or no
column can store (a NUL). It costs neither its own result nor any other: the text is
replaced before the result is queued, and again as a stored batch is read back."""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agent.reporter import Reporter
from app.agent.result_limits import fit_result

pytestmark = pytest.mark.unit

DATABASE = "pending_reports.db"


def _result(name: str, **fields: Any) -> dict[str, Any]:
    return {"display_name": name, "success": False, **fields}


def _reporter(
    tmp_path: Path, server: Callable[[httpx.Request], httpx.Response]
) -> Reporter:
    reporter = Reporter(
        {
            "agent_id": "a1",
            "server_url": "https://server.example",
            "auth_key": "k1",
            "report_storage_path": str(tmp_path),
            "report_max_retries": 1,
            "report_retry_delay": 0,
            "report_process_interval": 1,
        }
    )
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return reporter


def _stored(tmp_path: Path) -> int:
    conn = sqlite3.connect(tmp_path / DATABASE)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM pending_batches").fetchone()[0])
    finally:
        conn.close()


@pytest.mark.parametrize("odd", ["\ud800", "\x00", "\udfff\x00"])
def test_text_the_server_refuses_is_replaced_wherever_it_is(odd: str) -> None:
    fitted = fit_result(
        _result(
            "c",
            error=f"Value 'down{odd}'",
            response_data=odd,
            metrics={f"k{odd}": [{"records": (f"v{odd}", "\U0001f600")}]},
        )
    )

    # Compared as ASCII: a failure's report cannot carry a surrogate either.
    shown = r"\ufffd" * len(odd)
    text = json.dumps(fitted)
    assert f"Value 'down{shown}'" in text
    assert f'"response_data": "{shown}"' in text
    assert f'"k{shown}": [{{"records": ["v{shown}", ' in text
    assert fitted["display_name"] == "c"
    assert r"\ud83d\ude00" in text


def test_a_value_json_cannot_carry_leaves_the_rest_of_the_result() -> None:
    deep: dict[str, Any] = {}
    for _ in range(3000):
        deep = {"in": deep}
    fitted = fit_result(
        _result(
            "c",
            metrics={
                "nan": float("nan"),
                "huge": 10**5000,
                "when": datetime(2024, 1, 2, tzinfo=UTC),
                "deep": deep,
                "kept": [1, 2.5, True, None],
            },
        )
    )

    metrics = fitted["metrics"]
    assert (metrics["nan"], metrics["huge"]) == (None, None)
    assert metrics["when"] == "2024-01-02 00:00:00+00:00"
    assert metrics["kept"] == [1, 2.5, True, None]
    assert "nested too deep" in json.dumps(metrics["deep"])


async def test_one_targets_text_never_stops_the_agents_other_results(
    tmp_path: Path,
) -> None:
    received: list[str] = []

    def server(request: httpx.Request) -> httpx.Response:
        for check in json.loads(request.content)["checks"]:
            received.append(check["display_name"])
        return httpx.Response(200, json={"data": {}})

    reporter = _reporter(tmp_path, server)
    await reporter.start()
    await reporter.add_result(_result("odd", error="Value 'down \ud800'"))
    await reporter.add_result(_result("outage"))
    sent = await reporter.flush()
    # Given to the sender with no fitting, it is still no failure of the network.
    direct = await reporter.send_batch([_result("direct", metrics={"n": float("inf")})])
    await reporter.stop()

    assert (sent, direct) == (True, True)
    assert received == ["odd", "outage", "direct"]
    assert _stored(tmp_path) == 0


async def test_batches_already_stored_with_such_text_are_delivered(
    tmp_path: Path,
) -> None:
    """As an older release stored them: one stopped every batch behind it, and a NUL
    had the server refuse the outage it was in."""
    received: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        received.extend(json.loads(request.content)["checks"])
        return httpx.Response(200, json={"data": {}})

    first = _reporter(tmp_path, server)
    await first.start()
    await first.stop()
    conn = sqlite3.connect(tmp_path / DATABASE)
    for n, error in enumerate(["down \ud800", "down\x00", "down"]):
        batch = [_result(f"stored-{n}", error=error)]
        conn.execute(
            "INSERT INTO pending_batches (agent_id, created_at, batch_size, payload) "
            "VALUES ('a1', ?, 1, ?)",
            (time.time() + n, gzip.compress(json.dumps(batch).encode())),
        )
    conn.commit()
    conn.close()

    reporter = _reporter(tmp_path, server)
    await reporter.start()
    async with asyncio.timeout(10):
        while _stored(tmp_path):
            await asyncio.sleep(0.05)
    await reporter.stop()

    errors = [ascii(each["error"]) for each in received]
    assert errors == [r"'down \ufffd'", r"'down\ufffd'", "'down'"]
