"""The real agent, sending its traces to a collector: what leaves, and what never does.

The process is the agent's own entry point; the server and the collector are the test's.
Each value the agent must keep to itself is planted in a check, in what its target
answers, or in the agent's credentials, and looked for in every byte that was sent.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest
from _collector import AGENT_ID, Listener, Request, luxswirl, running, spans

pytestmark = pytest.mark.integration

PLANT = "pl4nted"
REGISTRATION = f"luxswirl_rk_{PLANT}{'a' * 25}"
KEY = f"luxswirl_ak_{PLANT}{'b' * 25}"
SECRET = f"luxswirl_rs_{PLANT}{'c' * 57}"
RUN = "CheckExecutor.run_check"
REPORT = "Reporter.report"
SENT = "Reporter.post_report"


def _check(number: int, check_type: str, target: str, **more: Any) -> dict[str, Any]:
    return {
        "id": f"0198c0de-0000-7000-8000-0000000001{number:02d}",
        "display_name": f"check {number}",
        "check_type": check_type,
        "target": target,
        "interval_seconds": 1,
        "timeout_seconds": 3,
        "enabled": True,
        **more,
    }


def _took(_: Request) -> tuple[int, bytes]:
    return 200, b""


@pytest.fixture
def target() -> Iterator[Listener]:
    listener = Listener(
        lambda _: (500, json.dumps({"note": PLANT, "user": f"{PLANT}@x.test"}).encode())
    )
    yield listener
    listener.close()


@pytest.fixture
def collector() -> Iterator[Listener]:
    listener = Listener(_took)
    yield listener
    listener.close()


@pytest.fixture
def server(target: Listener) -> Iterator[Listener]:
    host = f"127.0.0.1:{target.port}"
    closed = f"{PLANT}:{PLANT}@127.0.0.1:1/{PLANT}"
    listener = Listener(
        luxswirl(
            [
                _check(1, "http", f"http://u:{PLANT}@{host}/{PLANT}?k={PLANT}"),
                _check(
                    2,
                    "json",
                    f"http://{host}/{PLANT}",
                    json_path=f'note="{PLANT}"',
                    expected_value=PLANT,
                ),
                _check(
                    3,
                    "postgres",
                    f"postgresql://{closed}",
                    connection_string=f"postgresql://{closed}",
                    query=f"SELECT '{PLANT}'",
                ),
                _check(
                    4,
                    "mysql",
                    f"mysql://{closed}",
                    connection_string=f"mysql://{closed}",
                    query=f"SELECT '{PLANT}'",
                ),
                _check(5, "tcp", "127.0.0.1:1"),
                _check(6, "dns", f"{PLANT}.invalid", nameserver="127.0.0.1"),
                _check(
                    7,
                    "synthetic",
                    f"http://{host}/{PLANT}",
                    script_code=f"async def {PLANT}(page):\n    raise ValueError('{PLANT}')\n"
                    f"await {PLANT}(page)",
                    timeout_seconds=20,
                    interval_seconds=30,
                ),
                _check(8, "nonsense", f"http://{host}/{PLANT}"),
            ],
            key=KEY,
            secret=SECRET,
        )
    )
    yield listener
    listener.close()


def _sending_to(url: str, **more: str) -> dict[str, str]:
    return {
        "AUTH_KEY": REGISTRATION,
        "OTEL_EXPORTER_OTLP_ENDPOINT": url,
        "OTEL_BSP_SCHEDULE_DELAY": "200",
        **more,
    }


def _reports(server: Listener) -> list[dict[str, Any]]:
    return [
        json.loads(request.body)
        for request in server.requests
        if request.path.endswith("/reports")
    ]


def _results(server: Listener) -> dict[str, dict[str, Any]]:
    """The last result of each check."""
    return {
        check["display_name"]: check
        for report in _reports(server)
        for check in report["checks"]
    }


def test_runs_reports_and_heartbeats_arrive_and_nothing_private_does(
    tmp_path: Path, server: Listener, collector: Listener, target: Listener
) -> None:
    with running(tmp_path, server, **_sending_to(collector.url)) as agent:
        agent.wait_until(lambda: len(_results(server)) == 8, 60)
        agent.wait_until(lambda: len(_reports(server)) > 3)
        took = agent.stop()
    assert took < 10, took
    # The script ran, and said what it was told to.
    assert PLANT in str(_results(server)["check 7"]), _results(server)["check 7"]
    arrived = spans(collector)
    by_trace = {span.trace_id: span for span in arrived if span.name == RUN}

    # Each result names its run's trace, and the run says how it went.
    for result in _results(server).values():
        _, trace_id, span_id, _ = result["traceparent"].split("-")
        run = by_trace[trace_id]
        assert run.span_id == span_id
        assert run.parent_id == ""
        assert run.attributes["check.id"] == result["check_id"]
        assert run.attributes["agent.id"] == AGENT_ID
        assert run.attributes["check.success"] is result["success"]
        assert run.failed is not result["success"]
        if not result["success"]:
            kind = result.get("error_kind") or result.get("error_type") or "failed"
            assert run.attributes["error.type"] == kind

    # A report is linked to the runs it carries, and names its trace to the server.
    reports = [span for span in arrived if span.name == REPORT]
    assert {link for span in reports for link in span.links} <= set(by_trace)
    assert reports[-1].links
    assert reports[-1].attributes["report.outcome"] == "sent"
    sent = [r for r in server.requests if r.path.endswith("/reports")]
    clients = {span.span_id: span for span in arrived if span.name == SENT}
    for request in sent:
        _, trace_id, span_id, _ = request.headers["traceparent"].split("-")
        assert clients[span_id].trace_id == trace_id
        assert trace_id in {span.trace_id for span in reports}
        assert clients[span_id].attributes == {
            "code.function.name": SENT,
            "http.request.method": "POST",
            "http.response.status_code": 200,
        }
    assert any(span.name == "HeartbeatSender.heartbeat" for span in arrived)

    # A check's own request is a step of its run, which says how long it took alone.
    asked = [span for span in arrived if span.name == "VettedTransport.send"]
    assert {span.trace_id for span in asked} <= set(by_trace)
    assert asked
    assert all(
        span.attributes == {"code.function.name": "VettedTransport.send"}
        for span in asked
    )
    # A check asks its target what it asked before, and names no trace.
    assert target.requests
    for request in target.requests:
        assert not {"traceparent", "tracestate", "baggage"} & request.headers.keys()

    everything = collector.everything
    for private in (PLANT, PLANT.upper(), REGISTRATION, KEY, SECRET, "SELECT"):
        found = everything.find(private.encode())
        assert found < 0, everything[max(0, found - 200) : found + 60]


def test_off_nothing_is_added_to_a_result_or_a_request(
    tmp_path: Path, server: Listener, collector: Listener
) -> None:
    with running(tmp_path, server, AUTH_KEY=REGISTRATION) as agent:
        agent.wait_until(lambda: len(_results(server)) >= 6, 60)
        agent.stop()
    assert collector.requests == []
    assert all("traceparent" not in result for result in _results(server).values())
    assert all("traceparent" not in request.headers for request in server.requests)
    assert agent.about_the_collector() == []


class _Unhelpful:
    """A collector that takes connections and does with them as it likes."""

    def __init__(self, does: Callable[[socket.socket], None]) -> None:
        self._listening = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listening.getsockname()[1]}"
        self._does = does
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._listening.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(connection,), daemon=True).start()

    def _one(self, connection: socket.socket) -> None:
        try:
            self._does(connection)
        except OSError:
            pass
        finally:
            connection.close()

    def close(self) -> None:
        self._listening.close()


class _Down:
    """An address nobody listens at: held, so no other test's server is given it."""

    def __init__(self) -> None:
        self._held = socket.socket()
        self._held.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._held.getsockname()[1]}"

    def close(self) -> None:
        self._held.close()


def _hangs(connection: socket.socket) -> None:
    connection.recv(1)
    time.sleep(60)


def _refuses(connection: socket.socket) -> None:
    connection.recv(65536)
    connection.sendall(
        b"HTTP/1.1 429 " + PLANT.encode() + b"\r\nRetry-After: 1\r\n"
        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
    )
    connection.close()


def _not_http(connection: socket.socket) -> None:
    connection.recv(65536)
    while True:
        connection.sendall(b"\x00\xff rubbish\n" * 1000)


def _without_end(connection: socket.socket) -> None:
    connection.recv(65536)
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n")
    while True:
        connection.sendall(b"rubbish " * 8192)


def _drips(connection: socket.socket) -> None:
    connection.recv(65536)
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
    while True:
        connection.sendall(b"x")
        time.sleep(0.2)


@pytest.mark.parametrize(
    ("make", "says"),
    [
        pytest.param(_Down, "ConnectionError", id="down"),
        pytest.param(lambda: _Unhelpful(_hangs), "ReadTimeout", id="hangs"),
        pytest.param(lambda: _Unhelpful(_refuses), "HTTP 429", id="refuses"),
        pytest.param(lambda: _Unhelpful(_not_http), "ConnectionError", id="not-http"),
        pytest.param(lambda: _Unhelpful(_without_end), None, id="talks-without-end"),
        pytest.param(lambda: _Unhelpful(_drips), None, id="drips"),
    ],
)
def test_a_collector_that_is_no_help_costs_nothing(
    tmp_path: Path,
    target: Listener,
    make: Callable[[], _Unhelpful | _Down],
    says: str | None,
) -> None:
    """The checks run on time, the results arrive, the log is quiet, the stop in time."""
    checks = [
        _check(n, "http", f"http://127.0.0.1:{target.port}/{n}") for n in range(10)
    ]
    server = Listener(luxswirl(checks, key=KEY, secret=SECRET))
    collector = make()
    try:
        with running(
            tmp_path,
            server,
            **_sending_to(collector.url, OTEL_EXPORTER_OTLP_TIMEOUT="3"),
        ) as agent:
            agent.wait_until(lambda: len(_results(server)) == 10)
            began, before = time.monotonic(), len(target.requests)
            time.sleep(10)
            ran = (len(target.requests) - before) / (time.monotonic() - began)
            held = psutil.Process(agent.process.pid).memory_info().rss / 2**20
            took = agent.stop()
    finally:
        collector.close()
        server.close()
    assert ran > 6, f"{ran} runs a second of the 10 due"
    assert took < 10, took
    assert held < 400, f"{held:.0f} MiB"
    about = agent.about_the_collector()
    # Said once. An answer of 200 is taken for one, whatever comes after it.
    assert [line["attributes"]["reason"] for line in about] == ([says] if says else [])
    assert PLANT not in str(about)
