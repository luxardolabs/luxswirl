"""An operator's honest mistake in a collector's setting, on the agent."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from _collector import Listener, luxswirl, running

pytestmark = pytest.mark.integration

KEY = f"luxswirl_ak_{'b' * 32}"
SECRET = f"luxswirl_rs_{'c' * 64}"
REGISTRATION = f"luxswirl_rk_{'a' * 32}"


@pytest.fixture
def target() -> Iterator[Listener]:
    listener = Listener(lambda _: (200, b"{}"))
    yield listener
    listener.close()


@pytest.fixture
def server(target: Listener) -> Iterator[Listener]:
    check = {
        "id": "0198c0de-0000-7000-8000-000000000101",
        "display_name": "one",
        "check_type": "http",
        "target": f"http://127.0.0.1:{target.port}/",
        "interval_seconds": 1,
        "timeout_seconds": 3,
        "enabled": True,
    }
    listener = Listener(luxswirl([check], key=KEY, secret=SECRET))
    yield listener
    listener.close()


@pytest.mark.parametrize(
    "setting",
    [
        pytest.param({}, id="control"),
        pytest.param(
            {"OTEL_EXPORTER_OTLP_HEADERS": "x-honeycomb-team: pl4nted"}, id="a-colon"
        ),
        pytest.param({"OTEL_BSP_MAX_QUEUE_SIZE": "256"}, id="a-smaller-queue"),
    ],
)
def test_a_mistyped_setting_costs_no_check_and_tells_no_key(
    tmp_path: Path, server: Listener, target: Listener, setting: dict[str, str]
) -> None:
    collector = Listener(lambda _: (200, b""))
    try:
        with running(
            tmp_path,
            server,
            AUTH_KEY=REGISTRATION,
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.url,
            OTEL_BSP_SCHEDULE_DELAY="200",
            **setting,
        ) as agent:
            agent.wait_until(lambda: target.requests)
            agent.stop()
    finally:
        collector.close()
    assert [line[:500] for line in agent.output if "pl4nted" in line] == []


@pytest.mark.parametrize("sending", [True, False], ids=["sending", "off"])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "64", id="control"),
        pytest.param("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "-1", id="count-minus-one"),
        pytest.param("OTEL_PYTHON_EXCLUDED_URLS", "*/health", id="excluded-glob"),
        pytest.param("OTEL_PYTHON_HTTPX_EXCLUDED_URLS", "*", id="httpx-glob"),
    ],
)
def test_a_setting_opentelemetry_would_refuse_costs_no_check(
    tmp_path: Path,
    server: Listener,
    target: Listener,
    name: str,
    value: str,
    sending: bool,
) -> None:
    collector = Listener(lambda _: (200, b""))
    more = {name: value, "OTEL_BSP_SCHEDULE_DELAY": "200"}
    if sending:
        more["OTEL_EXPORTER_OTLP_ENDPOINT"] = collector.url
    try:
        with running(tmp_path, server, AUTH_KEY=REGISTRATION, **more) as agent:
            agent.wait_until(
                lambda: (
                    target.requests
                    and any(r.path.endswith("/reports") for r in server.requests)
                )
            )
            agent.stop()
    finally:
        collector.close()


def test_a_collector_that_drips_its_headers_is_spoken_of(
    tmp_path: Path, server: Listener, target: Listener
) -> None:
    """An answer a byte at a time: each try ends at its timeout, and the log says so."""
    listening = socket.create_server(("127.0.0.1", 0))
    tries: list[float] = []

    def drip(connection: socket.socket) -> None:
        try:
            connection.recv(65536)
            tries.append(time.monotonic())
            connection.sendall(b"HTTP/1.1 200 OK\r\nX-A: ")
            while True:
                connection.sendall(b"a")
                time.sleep(0.5)
        except OSError:
            connection.close()

    def serve() -> None:
        while True:
            try:
                connection, _ = listening.accept()
            except OSError:
                return
            threading.Thread(target=drip, args=(connection,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    with running(
        tmp_path,
        server,
        AUTH_KEY=REGISTRATION,
        OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{listening.getsockname()[1]}",
        OTEL_BSP_SCHEDULE_DELAY="200",
        OTEL_EXPORTER_OTLP_TIMEOUT="2",
    ) as agent:
        agent.wait_until(lambda: tries)
        time.sleep(15)
        ran = len(target.requests)
        took = agent.stop()
    listening.close()
    assert ran > 8
    assert took < 10
    assert len(tries) > 1, "one try, 15 s long, with a timeout of 2 s"
    assert agent.about_the_collector()
