"""The agent's jobs and hand-run checks, and a setting its operator mistypes."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _collector import Listener, Request, luxswirl, running, spans

pytestmark = pytest.mark.integration

PLANT = "pl4nted"
KEY = f"luxswirl_ak_{PLANT}{'b' * 25}"
SECRET = f"luxswirl_rs_{PLANT}{'c' * 57}"
REGISTRATION = f"luxswirl_rk_{PLANT}{'a' * 25}"
RUN_ID = "0198c0de-0000-7000-8000-0000000009"


@pytest.fixture
def target() -> Iterator[Listener]:
    listener = Listener(lambda _: (500, PLANT.encode()))
    yield listener
    listener.close()


@pytest.fixture
def collector() -> Iterator[Listener]:
    listener = Listener(lambda _: (200, b""))
    yield listener
    listener.close()


def _check(target: Listener, **more: Any) -> dict[str, Any]:
    return {
        "id": "0198c0de-0000-7000-8000-000000000101",
        "display_name": "one",
        "check_type": "http",
        "target": f"http://u:{PLANT}@127.0.0.1:{target.port}/{PLANT}?k={PLANT}",
        "interval_seconds": 1,
        "timeout_seconds": 3,
        "enabled": True,
        **more,
    }


@pytest.mark.parametrize("sending", [False, True], ids=["off", "sending"])
@pytest.mark.parametrize("named", ["tracecontext,baggage", "b3"])
def test_a_propagator_that_is_not_installed_does_not_stop_the_agent(
    tmp_path: Path, target: Listener, collector: Listener, named: str, sending: bool
) -> None:
    server = Listener(luxswirl([_check(target)], key=KEY, secret=SECRET))
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url} if sending else {}
    try:
        with running(
            tmp_path, server, AUTH_KEY=REGISTRATION, OTEL_PROPAGATORS=named, **env
        ) as agent:
            agent.wait_until(lambda: target.requests)
            agent.stop()
    finally:
        server.close()


def test_a_scan_and_runs_by_hand_leave_nothing_private(
    tmp_path: Path, target: Listener, collector: Listener
) -> None:
    usual = luxswirl([_check(target)], key=KEY, secret=SECRET)
    given = threading.Event()
    claimed = threading.Event()
    host = f"127.0.0.1:{target.port}"
    orders = [
        _check(target, id="0198c0de-0000-7000-8000-000000000201", display_name="hand"),
        _check(
            target,
            id="0198c0de-0000-7000-8000-000000000202",
            display_name="script",
            check_type="synthetic",
            timeout_seconds=20,
            script_code=f"raise ValueError('{PLANT} http://{host}/{PLANT}')",
        ),
    ]

    def answer(request: Request) -> tuple[int, bytes]:
        path = request.path.partition("?")[0]
        if path.endswith("/check-runs/claim"):
            runs = []
            if not claimed.is_set():
                claimed.set()
                runs = [
                    {"run_id": f"{RUN_ID}{n:02d}", "check": check, "report": n == 0}
                    for n, check in enumerate(orders)
                ]
            return 200, json.dumps({"data": {"runs": runs}}).encode()
        if "/check-runs/" in path:
            return 200, json.dumps({"data": {"taken": True}}).encode()
        if path.endswith("/start"):
            return 200, json.dumps({"data": {"status": "running"}}).encode()
        status, body = usual(request)
        if path.endswith("/heartbeat"):
            data = json.loads(body)["data"]
            data["check_runs_waiting"] = not claimed.is_set()
            if not given.is_set():
                given.set()
                data["jobs"] = [
                    {
                        "id": "0198c0de-0000-7000-8000-000000000301",
                        "job_id": "0198c0de-0000-7000-8000-000000000301",
                        "job_type": "network_scan",
                        "params": {
                            "subnet": "127.0.0.0/30",
                            "ports": [target.port],
                            "timeout": 1,
                        },
                    }
                ]
            body = json.dumps({"data": data}).encode()
        return status, body

    server = Listener(answer)

    def sent(part: str) -> list[Request]:
        return [r for r in server.requests if part in r.path]

    try:
        with running(
            tmp_path,
            server,
            AUTH_KEY=REGISTRATION,
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.url,
            OTEL_BSP_SCHEDULE_DELAY="200",
        ) as agent:
            agent.wait_until(
                lambda: (
                    len([r for r in sent("/check-runs/") if "/result" in r.path]) >= 2
                    and sent("/results")
                ),
                60,
            )
            agent.stop()
    finally:
        server.close()
    assert PLANT.encode() in b"".join(r.body for r in sent("/check-runs/"))
    assert b"127.0.0.1" in sent("/results")[0].body, sent("/results")[0].body
    names = {span.name for span in spans(collector)}
    assert "CheckExecutor.run_check" in names, names
    everything = collector.everything
    for private in (PLANT, "127.0.0.0", str(target.port), "ValueError: "):
        found = everything.find(private.encode())
        assert found < 0, (private, everything[max(0, found - 200) : found + 60])
    for request in target.requests:
        assert not {"traceparent", "baggage", "tracestate"} & request.headers.keys()
