"""What is said of a collector, and what of the operator's OTEL_ settings is kept."""

from __future__ import annotations

import os

import pytest
from app.shared import otlp
from app.shared.otel_settings import settle
from app.shared.otlp import CollectorSession, refused_settings_said

pytestmark = pytest.mark.unit

URL = "http://u:pl4nted@collector.test:4318/pl4nted/v1/traces"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(otlp.time, "monotonic", lambda: now[0])
    return now


def _said(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        "down" if "takes nothing" in record.getMessage() else "well"
        for record in caplog.records
        if record.name == "luxswirl.telemetry"
    ]


def test_down_is_said_once_an_hour(
    clock: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    session = CollectorSession("traces")
    with caplog.at_level("INFO"):
        for _ in range(3 * 360):
            session._note(URL, "ConnectionError")
            clock[0] += 10
    assert _said(caplog) == ["down"] * 3
    assert "pl4nted" not in str([vars(record) for record in caplog.records])


def test_one_that_comes_and_goes_costs_a_few_lines_and_is_told_of_truly_in_the_end(
    clock: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    session = CollectorSession("traces")
    with caplog.at_level("INFO"):
        for _ in range(100):
            session._note(URL, "HTTP 503")
            session._note(URL, None)
            clock[0] += 10
        assert _said(caplog) == ["down", "well"] * 3
        clock[0] += 3600
        session._note(URL, "HTTP 503")
    assert _said(caplog)[-1] == "down"


def test_one_that_was_always_well_is_not_spoken_of(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO"):
        CollectorSession("traces")._note(URL, None)
    assert _said(caplog) == []


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("10", "10"),
        ("60", "60"),
        ("10000", "60.0"),
        ("inf", "60.0"),
        ("nan", "60.0"),
        ("10s", "10s"),
        ("", ""),
    ],
)
def test_a_timeout_in_milliseconds_is_a_minute(
    monkeypatch: pytest.MonkeyPatch, said: str, kept: str
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", said)
    monkeypatch.setenv("OTEL_PROPAGATORS", "b3")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", "*")
    settle()
    assert os.environ["OTEL_EXPORTER_OTLP_TIMEOUT"] == kept
    assert os.environ["OTEL_PROPAGATORS"] == "none"
    assert not [name for name in os.environ if "CAPTURE_HEADERS" in name]


def test_only_what_says_where_and_what_to_send_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in [name for name in os.environ if name.startswith("OTEL_")]:
        monkeypatch.delenv(name)
    kept = {
        "OTEL_BSP_MAX_QUEUE_SIZE": "4096",
        "OTEL_EXPORTER_OTLP_CERTIFICATE": "/etc/ca.pem",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces",
        "OTEL_RESOURCE_ATTRIBUTES": "team=blue",
        "OTEL_TRACES_SAMPLER_ARG": "0.1",
    }
    unread = {
        "OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT": "",
        "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS": "*",
        "OTEL_SETTING_OF_A_LATER_VERSION": "x",
        "OTEL_SPAN_EVENT_COUNT_LIMIT": "-1",
    }
    for name, value in {**kept, **unread}.items():
        monkeypatch.setenv(name, value)
    settle()
    left = {n: v for n, v in os.environ.items() if n.startswith("OTEL_")}
    assert left == {
        **kept,
        "OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT": "4000",
        "OTEL_PROPAGATORS": "none",
    }


def test_a_refused_setting_costs_the_traces_alone_and_no_value_is_told(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://u:pl4nted@c:4318")
    monkeypatch.setenv("OTEL_BSP_MAX_QUEUE_SIZE", "256")
    with refused_settings_said("traces"):
        raise ValueError("Port could not be cast to integer value as 'pl4nted'")
    [record] = [r for r in caplog.records if r.name == "luxswirl.telemetry"]
    given = vars(record)["settings_given"]
    assert {"OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_BSP_MAX_QUEUE_SIZE"} <= set(given)
    assert "pl4nted" not in str(vars(record))
