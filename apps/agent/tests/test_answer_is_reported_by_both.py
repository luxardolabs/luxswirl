"""What an http check reports of its answer, a json check reports too: its status, time,
headers, size and certificate, on a failure as well, and nothing a secret is in."""

from __future__ import annotations

import json
import ssl
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from app.checks import _answered
from app.checks.base import BaseCheck
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from test_mask_of_what_a_script_and_a_site_say import _sent
from test_request_settings import VALUE, _certificate, _check, _secret, sites

pytestmark = pytest.mark.unit
__all__ = ["sites"]

BOTH = pytest.mark.parametrize("kind", [HTTPCheck, JSONCheck], ids=["http", "json"])
BODY = '{"ok": "yes"}'


def _answers(status: str = "200 OK", more: str = "") -> Callable[[str], str]:
    return lambda _: (
        f"HTTP/1.1 {status}\r\nX-Served-By: a1\r\n{more}"
        f"Content-Length: {len(BODY)}\r\n\r\n{BODY}"
    )


def _asking(kind: type[BaseCheck], target: str, **config: Any) -> BaseCheck:
    query = {"json_path": "ok", "expected_value": "yes"} if kind is JSONCheck else {}
    return _check(kind, target, **{"verify_ssl": False, **query, **config})


@pytest.fixture
def tls(tmp_path: Path) -> ssl.SSLContext:
    return _certificate(tmp_path, "origin.example.test", days=5)


# What makes an answer that arrives fail its check, by the type of check.
WRONG: dict[type[BaseCheck], dict[str, Any]] = {
    HTTPCheck: {"assertions": [{"on": "body", "op": "contains", "value": "no"}]},
    JSONCheck: {"expected_value": "no"},
}


@BOTH
@pytest.mark.parametrize("why", ["passes", "status", "content"])
async def test_the_answer_and_its_certificate_are_reported(
    sites: Callable[..., Any], tls: ssl.SSLContext, kind: type[BaseCheck], why: str
) -> None:
    status = "503 Down" if why == "status" else "200 OK"
    site = await sites(_answers(status), tls)
    config = WRONG[kind] if why == "content" else {}
    result = await _asking(kind, f"https://127.0.0.1:{site.port}/", **config).run()

    assert result["success"] is (why == "passes"), result
    code = int(status[:3])
    assert result.get("http_status_code") == code, result
    assert result["http_response_time_ms"] == result["latency_ms"]
    told = result["metrics"]["response"]
    assert (told["status_code"], told["response_size"]) == (code, len(BODY))
    assert told["headers"]["x-served-by"] == "a1"
    assert told["latency_ms"] == result["latency_ms"]
    assert told["ssl_certificate"]["subject"] == "origin.example.test"
    assert told["ssl_certificate"]["expiration_date"].endswith("GMT")


@BOTH
async def test_connect_to_reports_the_certificate_of_its_own_connection(
    sites: Callable[..., Any], tls: ssl.SSLContext, kind: type[BaseCheck]
) -> None:
    names: list[str | None] = []
    tls.sni_callback = lambda _sock, name, _ctx: names.append(name)
    site = await sites(_answers(), tls)
    result = await _asking(
        kind, "https://origin.example.test/", connect_to=f"127.0.0.1:{site.port}"
    ).run()

    assert result["success"], result
    assert names == ["origin.example.test"], "the certificate took a second connection"
    certificate = result["metrics"]["response"]["ssl_certificate"]
    assert certificate["subject"] == "origin.example.test"


@BOTH
async def test_a_late_certificate_leaves_the_result_and_its_time_alone(
    sites: Callable[..., Any],
    tls: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
    kind: type[BaseCheck],
) -> None:
    asked: list[str] = []

    def slow(hostname: str, *_: object) -> None:
        asked.append(hostname)
        time.sleep(2)

    monkeypatch.setattr(_answered, "read_certificate", slow)
    site = await sites(_answers(), tls)
    begun = time.monotonic()
    result = await _asking(kind, f"https://127.0.0.1:{site.port}/", timeout=1).run()

    assert time.monotonic() - begun < 1
    assert asked == ["127.0.0.1"], "no certificate was asked for"
    assert result["success"], result
    assert "ssl_certificate" not in result["metrics"]["response"]


@BOTH
async def test_a_secret_the_answer_repeats_is_in_nothing_reported(
    sites: Callable[..., Any], tmp_path: Path, kind: type[BaseCheck]
) -> None:
    """In a header, and in the certificate, which is read on a connection of its own."""
    value = VALUE.replace("/", "-")
    tls = _certificate(tmp_path, value, days=5)
    site = await sites(_answers(more=f"X-Echo: {value}\r\n"), tls)
    origin = f"https://127.0.0.1:{site.port}"
    check = _asking(
        kind,
        origin,
        headers={"X-Token": "{{secret:s}}"},
        secrets=_secret(origin, value=value, allow_unverified_tls=True),
    )
    sent = await _sent(check)

    assert value in site.asked[0]
    told = json.loads(sent)["metrics"]["response"]
    assert told["headers"]["x-echo"] == "***"
    assert told["ssl_certificate"]["subject"] == "***"
    assert value not in sent


@BOTH
async def test_a_plain_http_target_has_no_certificate(
    sites: Callable[..., Any], kind: type[BaseCheck]
) -> None:
    site = await sites(_answers())
    result = await _asking(kind, f"http://127.0.0.1:{site.port}/").run()
    assert result["success"], result
    assert "ssl_certificate" not in result["metrics"]["response"]
