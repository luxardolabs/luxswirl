"""A check the agent cannot load reports a failed result saying why.

Left out of the run it would read "unknown" for ever and alert nobody. It runs
at its own interval, its error holds no credential, the checks beside it are
untouched, and it runs again as itself once the server's list carries a check
that loads.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_manager import CheckManager
from app.agent.check_slots import CheckSlots
from app.checks.base import BaseCheck
from app.checks.dns import DNSCheck
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.checks.mysql import MySQLCheck
from app.checks.ping import PingCheck
from app.checks.postgres import PostgreSQLCheck
from app.checks.synthetic import SyntheticCheck
from app.checks.tcp import TCPCheck

pytestmark = pytest.mark.unit

SECRET = "s3cr3t-value"
TYPES: dict[str, type[BaseCheck]] = {
    "ping": PingCheck,
    "http": HTTPCheck,
    "tcp": TCPCheck,
    "json": JSONCheck,
    "dns": DNSCheck,
    "mysql": MySQLCheck,
    "postgres": PostgreSQLCheck,
    "synthetic": SyntheticCheck,
}


def _server_check(check_type: str, target: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "display_name": f"{check_type}-{uuid4().hex[:6]}",
        "check_type": check_type,
        "target": target,
        "interval_seconds": 45,
        "timeout_seconds": 5,
        "retry_attempts": 3,
        "enabled": True,
        **fields,
    }


async def _load(
    monkeypatch: pytest.MonkeyPatch,
    *served: dict[str, Any],
    config: dict[str, Any] | None = None,
    types: dict[str, type[BaseCheck]] | None = None,
) -> tuple[CheckManager, list[BaseCheck]]:
    manager = CheckManager(
        config=config or {},
        cache_file=Path("/nonexistent/cache"),
        credentials=None,
        on_orphaned_agent=None,
    )
    for name, check_class in (types or TYPES).items():
        manager.register_check_type(name, check_class)

    async def fetch() -> list[dict[str, Any]]:
        return list(served)

    monkeypatch.setattr(manager, "fetch_checks_from_server", fetch)
    monkeypatch.setattr(manager, "save_checks_cache", lambda *_: None)
    return manager, await manager.load_checks()


async def _result(manager: CheckManager, check: BaseCheck) -> dict[str, Any]:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    executor = CheckExecutor(
        config={"agent_id": "a1"},
        metrics=defaultdict(int),
        check_stats=manager.check_stats,
        semaphore=CheckSlots(1),
        result_queue=queue,
        last_state={},
        run_id="r1",
    )
    await executor.run_check(check)
    return queue.get_nowait()


BAD: dict[str, tuple[dict[str, Any], str]] = {
    "tcp without a port": (_server_check("tcp", "192.0.2.10"), "has no port"),
    "tcp port no number": (
        _server_check("tcp", f"192.0.2.10:{SECRET}"),
        "must be a number",
    ),
    "tcp port out of range": (
        _server_check("tcp", "192.0.2.10:70000"),
        "must be a number",
    ),
    "tcp bare ipv6": (_server_check("tcp", "2001:db8::10"), "has no port"),
    "http not a url": (_server_check("http", f"user:{SECRET}@host"), "http://"),
    "json without a path": (
        _server_check("json", "https://192.0.2.10/", expected_value="1"),
        "json_path",
    ),
    "json not a url": (_server_check("json", f"user:{SECRET}@host"), "http://"),
    "ping a url": (_server_check("ping", f"https://u:{SECRET}@h/"), "protocol"),
    "dns without a type": (_server_check("dns", "example.test"), "record_type"),
    "mysql wrong scheme": (
        _server_check("mysql", "db", connection_string=f"{SECRET}://u:{SECRET}@h/d"),
        "must be mysql://",
    ),
    "mysql unparsable": (
        _server_check("mysql", "db", connection_string=f"mysql://u:{SECRET}\u2100@h/"),
        "cannot be parsed",
    ),
    "postgres wrong scheme": (
        _server_check("postgres", f"{SECRET}:{SECRET}@h/d"),
        "must be postgres://",
    ),
    "postgres unparsable": (
        _server_check("postgres", f"postgres://u:{SECRET}\u2100@h/"),
        "cannot be parsed",
    ),
    "synthetic without a script": (
        _server_check("synthetic", "https://192.0.2.10/"),
        "script_code",
    ),
    "a type of a later release": (
        _server_check("carrier_pigeon", "192.0.2.10"),
        "does not run carrier_pigeon checks",
    ),
}


@pytest.mark.parametrize(("served", "reason"), BAD.values(), ids=BAD.keys())
async def test_a_check_that_cannot_load_reports_why(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    served: dict[str, Any],
    reason: str,
) -> None:
    good = _server_check("ping", "192.0.2.20")
    manager, checks = await _load(monkeypatch, served, good)

    assert [str(c.check_id) for c in checks] == [served["id"], good["id"]]
    assert isinstance(checks[1], PingCheck)
    assert checks[0].config["interval"] == 45  # the check's own

    result = await _result(manager, checks[0])

    assert result["check_id"] == served["id"]
    assert result["check_type"] == served["check_type"]
    assert result["success"] is False
    assert result["error"].startswith("Invalid configuration: ")
    assert reason in result["error"]
    assert SECRET not in result["error"]
    # The category every release of the server takes, and the kind beside it.
    assert (result["error_type"], result["error_kind"]) == (
        "unknown_error",
        "invalid_config",
    )
    assert result["metrics"]["attempts"] == 1  # retry_attempts=3 is not used
    assert SECRET not in caplog.text


async def test_an_unexpected_error_loading_a_check_names_its_class_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Broken(PingCheck):
        def validate_config(self, config: dict[str, Any]) -> None:
            raise RuntimeError(f"cannot take {SECRET}")

    good = _server_check("http", "https://192.0.2.20/")
    manager, checks = await _load(
        monkeypatch,
        _server_check("ping", "192.0.2.10"),
        good,
        types={**TYPES, "ping": _Broken},
    )

    assert isinstance(checks[1], HTTPCheck)
    result = await _result(manager, checks[0])
    assert result["success"] is False
    assert result["error"] == "The agent could not load this check: RuntimeError"
    assert result["error_kind"] == "unknown_error"


async def test_a_disabled_check_that_cannot_load_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, checks = await _load(
        monkeypatch, _server_check("tcp", "192.0.2.10", enabled=False)
    )
    assert checks == []


async def test_a_check_that_loads_again_runs_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = _server_check("tcp", "192.0.2.10")
    _, (before,) = await _load(monkeypatch, served)
    _, (after,) = await _load(monkeypatch, {**served, "target": "192.0.2.10:8007"})

    assert not isinstance(before, TCPCheck)
    assert isinstance(after, TCPCheck)
    assert (after.config["target"], after.config["port"]) == ("192.0.2.10", 8007)


@pytest.mark.parametrize(
    ("config", "expected"), [({"interval": 90}, 90), ({}, 60), ({"interval": None}, 60)]
)
async def test_a_check_with_no_interval_runs_at_the_agents(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], expected: int
) -> None:
    """The server sends null; the run loop compares the interval with a number,
    so a null there would end the loop for every check."""
    _, checks = await _load(
        monkeypatch,
        _server_check("ping", "192.0.2.10", interval_seconds=None),
        _server_check("tcp", "192.0.2.10", interval_seconds=None),
        config=config,
    )
    assert [c.config["interval"] for c in checks] == [expected, expected]


@pytest.mark.parametrize(
    ("target", "endpoint"),
    [
        ("192.0.2.10:8007", ("192.0.2.10", 8007)),
        ("db.example.test:5432", ("db.example.test", 5432)),
        ("[::1]:443", ("::1", 443)),
        ("[2001:db8::1]:443", ("2001:db8::1", 443)),
        # Written without brackets: read as its address and the port behind it.
        ("2001:db8::1:443", ("2001:db8::1", 443)),
        ("tcp://db.example.test:5432", ("db.example.test", 5432)),
    ],
)
async def test_a_tcp_target_is_read_as_its_host_and_port(
    monkeypatch: pytest.MonkeyPatch, target: str, endpoint: tuple[str, int]
) -> None:
    _, (check,) = await _load(monkeypatch, _server_check("tcp", target))
    assert isinstance(check, TCPCheck)
    assert (check.config["target"], check.config["port"]) == endpoint


@pytest.mark.parametrize("target", ["", "h", "[::1]", "h:0", "[h]:1", "h:1_0"])
async def test_a_tcp_target_with_no_usable_port_does_not_load(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    _, (check,) = await _load(monkeypatch, _server_check("tcp", target))
    assert not isinstance(check, TCPCheck)
