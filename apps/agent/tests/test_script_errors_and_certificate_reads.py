"""A script's errors of any kind, a secret in them masked, and the certificate read beside a
peer that stalls, under the SSRF policy, and of a certificate no parser reads."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import ssl
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.agent import http_client
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks import _answered, _browser_driver, _ssrf_policy
from app.checks import synthetic as synthetic_mod
from app.checks.base import BaseCheck
from app.checks.synthetic import SyntheticCheck
from test_answer_is_reported_by_both import BOTH, _answers, _asking
from test_mask_of_what_a_script_and_a_site_say import _sent
from test_request_settings import _certificate, _secret, sites
from test_synthetic_error_type import _Playwright, _run

pytestmark = [
    pytest.mark.unit,
    # The stalling servers below leave their streams to the collector.
    pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning"),
]
__all__ = ["sites"]


@pytest.fixture
def tls(tmp_path: Path) -> ssl.SSLContext:
    return _certificate(tmp_path, "origin.example.test", days=5)


# --- a script's errors ---------------------------------------------------------


@pytest.mark.parametrize(
    "errors",
    [
        pytest.param("['Login failed']", id="list"),
        pytest.param("('Login failed',)", id="tuple"),
        pytest.param("{'Login failed'}", id="set"),
        pytest.param("map(str, ['Login failed'])", id="map"),
        pytest.param("(e for e in ['Login failed'])", id="generator"),
        pytest.param("{'login': 'Login failed'}.values()", id="dict-values"),
    ],
)
async def test_errors_in_another_collection_say_what_failed(
    monkeypatch: pytest.MonkeyPatch, errors: str
) -> None:
    result = await _run(
        monkeypatch,
        f"async def run_check(page):\n    return {{'status': 'failure', 'errors': {errors}}}\n",
    )
    assert result["error"] == "Login failed"


async def test_an_empty_set_of_errors_is_no_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _run(
        monkeypatch,
        "async def run_check(page):\n    return {'status': 'success', 'errors': set()}\n",
    )
    assert result["metrics"]["synthetic"]["errors"] == []


VALUE = 'pa"ss-word1'
# As Playwright quotes a selector, and a site's JSON answer what it was sent.
ECHO = "'refused: ' + params.secrets['s'].replace('\"', chr(92) + '\"')"


@pytest.mark.parametrize(
    "errors",
    [
        pytest.param(f"[{ECHO}]", id="control-text"),
        pytest.param(f"[{{'step': 'login', 'error': {ECHO}}}]", id="dict-in-list"),
        pytest.param(f"{{'login': {ECHO}}}", id="dict"),
        pytest.param(f"[['login', {ECHO}]]", id="list-in-list"),
        pytest.param(f"{{{ECHO}}}", id="set"),
        pytest.param(f"[KeyError({ECHO})]", id="key-error"),
    ],
)
async def test_a_secret_in_errors_that_are_no_text_is_masked(
    monkeypatch: pytest.MonkeyPatch, errors: str
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", _Playwright)
    check = SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "s",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": (
                "async def run_check(page, target, params):\n"
                f"    return {{'status': 'failure', 'errors': {errors}}}\n"
            ),
            "script_secrets": ["s"],
            "secrets": _secret(
                "https://site.example.test", value=VALUE, allow_scripts=True
            ),
        }
    )
    sent = json.loads(await _sent(check))
    assert "ss-word1" not in sent["error"], sent["error"]
    assert "ss-word1" not in json.dumps(sent["metrics"])


async def test_a_secret_playwright_quotes_in_a_dict_of_errors_is_masked(
    sites: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the image's own Chromium: the text a locator looks for is quoted as JSON."""
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH", "/home/luxswirl/.cache/ms-playwright"
    )
    monkeypatch.setattr(_browser_driver.tempfile, "tempdir", str(tmp_path))
    site = await sites(
        lambda _: (
            "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nok"
        )
    )
    origin = f"http://127.0.0.1:{site.port}"
    check = SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "s",
            "check_type": "synthetic",
            "target": origin,
            "timeout": 60,
            "script_code": (
                "async def run_check(page, target, params):\n"
                "    errors = []\n"
                "    await page.goto(target)\n"
                "    try:\n"
                "        await page.get_by_text(params.secrets['s']).click(timeout=300)\n"
                "    except Exception as e:\n"
                "        errors.append({'step': 'login', 'error': str(e)})\n"
                "    return {'status': 'failure' if errors else 'success', 'errors': errors}\n"
            ),
            "script_secrets": ["s"],
            "secrets": _secret(origin, value=VALUE, allow_scripts=True),
        }
    )
    sent = json.loads(await _sent(check))
    assert "login" in sent["error"]
    assert "ss-word1" not in json.dumps(sent["metrics"])
    assert "ss-word1" not in sent["error"]


# --- the certificate read, a peer that stalls ------------------------------------


class Second:
    """Answers the first connection, and treats each later one as `mode` says."""

    def __init__(self, mode: str, tls: ssl.SSLContext) -> None:
        self.mode, self.tls = mode, tls
        self.connections = 0
        self.first = 1
        self._server: asyncio.Server | None = None
        self.port = 0

    async def open(self) -> Second:
        # Plain TCP in front, handing the first ones to a TLS server behind.
        async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
                while True:
                    await r.readuntil(b"\r\n\r\n")
                    w.write(_answers()("").encode())
                    await w.drain()

        behind = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=self.tls)
        self._behind = behind
        port = behind.sockets[0].getsockname()[1]

        async def pump(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            with contextlib.suppress(ConnectionError):
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            w.close()

        async def front(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            self.connections += 1
            if self.connections > self.first:
                with contextlib.suppress(ConnectionError):
                    if self.mode == "trickle":
                        w.write(b"\x16\x03\x03\x40\x00")
                        for _ in range(200):
                            w.write(b"\x00")
                            await w.drain()
                            await asyncio.sleep(0.05)
                    else:
                        await asyncio.sleep(10)
                w.close()
                return
            br, bw = await asyncio.open_connection("127.0.0.1", port)
            await asyncio.gather(pump(r, bw), pump(br, w))

        self._server = await asyncio.start_server(front, "127.0.0.1", 0, backlog=1000)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def close(self) -> None:
        for server in (self._server, self._behind):
            if server:
                server.close()
                server.close_clients()


@pytest_asyncio.fixture
async def seconds() -> AsyncIterator[Callable[..., Any]]:
    opened: list[Second] = []

    async def make(mode: str, tls: ssl.SSLContext) -> Second:
        opened.append(await Second(mode, tls).open())
        return opened[-1]

    yield make
    await http_client.aclose_all()
    for each in opened:
        await each.close()


def _executor(queue: asyncio.Queue[dict[str, Any]]) -> CheckExecutor:
    return CheckExecutor(
        {"agent_id": "a"},
        {
            "checks_executed": 0,
            "checks_succeeded": 0,
            "checks_failed": 0,
            "result_queue_max_size": 0,
        },
        {},
        CheckSlots(500),
        queue,
        {},
        "r",
    )


@BOTH
@pytest.mark.parametrize("mode", ["stall", "trickle"])
@pytest.mark.parametrize("timeout", [0.5, 2])
async def test_a_stalled_probe_costs_the_run_nothing(
    seconds: Callable[..., Any],
    tls: ssl.SSLContext,
    kind: type[BaseCheck],
    mode: str,
    timeout: float,
) -> None:
    site = await seconds(mode, tls)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    begun = time.monotonic()
    await _executor(queue).run_check(
        _asking(
            kind,
            f"https://127.0.0.1:{site.port}/",
            timeout=timeout,
            latency_fail_ms=400,
            retry_attempts=2,
            retry_interval=0.1,
            interval=30,
        )
    )
    took = time.monotonic() - begun
    result = queue.get_nowait()
    assert result["success"], result
    assert result["metrics"]["attempts"] == 1
    assert "ssl_certificate" not in result["metrics"]["response"]
    assert site.connections == 2
    assert took < timeout


# --- the SSRF policy --------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "private", "dials"),
    [
        ("https://public.test/", False, True),
        ("https://rebound.test/", False, False),
        ("https://inside.test/", True, False),
        ("https://inside.test/", False, True),
        ("https://[::ffff:169.254.169.254]/", False, False),
        ("https://[64:ff9b::a9fe:a9fe]/", False, False),
        ("https://[::1]/", True, False),
        ("https://[fd00::1]/", True, False),
        ("https://[fd00:ec2::254]/", False, False),
        ("https://169.254.169.254./", False, False),
        ("https://2852039166/", False, False),
        ("https://0xa9fea9fe/", False, False),
        ("https://u:p@169.254.169.254/", False, False),
    ],
)
async def test_the_probe_dials_no_refused_address(
    monkeypatch: pytest.MonkeyPatch, target: str, private: bool, dials: bool
) -> None:
    real = socket.getaddrinfo
    names = {
        "public.test": "8.8.4.4",
        "rebound.test": "169.254.169.254",
        "inside.test": "10.0.0.7",
    }

    def resolve(host: Any, port: Any, *a: Any, **k: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else str(host)
        if name in names:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (names[name], 0))]
        return real(host, port, *a, **k)

    dialled: list[Any] = []

    def connect(address: Any, *a: Any, **k: Any) -> Any:
        dialled.append(address)
        raise OSError("not in a test")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setitem(_ssrf_policy._policy, "block_private_networks", private)
    assert await _answered.certificate_of(target, 2, 2) is None
    assert bool(dialled) is dials, dialled


@BOTH
async def test_an_ipv6_target_reports_its_certificate(
    tls: ssl.SSLContext, kind: type[BaseCheck]
) -> None:
    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            await r.readuntil(b"\r\n\r\n")
            w.write(_answers()("").encode())
            await w.drain()
        w.close()

    server = await asyncio.start_server(serve, "::1", 0, ssl=tls)
    try:
        port = server.sockets[0].getsockname()[1]
        result = await _asking(kind, f"https://[::1]:{port}/").run()
    finally:
        await http_client.aclose_all()
        server.close()
        server.close_clients()
    assert result["success"], result
    told = result["metrics"]["response"]
    assert told["ssl_certificate"]["subject"] == "origin.example.test"


# --- a certificate no parser reads ---------------------------------------------------


@pytest.mark.parametrize("mangled", [False, True], ids=["control", "mangled"])
def test_a_certificate_whose_name_is_no_text_is_none(
    tmp_path: Path, mangled: bool
) -> None:
    """With `connect_to` the certificate is read in the check's own run, so what its parser
    raises would fail a check that passed."""
    _certificate(tmp_path, "origin.example.test", days=5)
    pem = next(tmp_path.glob("*.pem")).read_text()
    der = ssl.PEM_cert_to_DER_cert(pem[pem.index("-----BEGIN CERTIFICATE-----") :])
    # The common name's tag: a UTF-8 text, or a bit string.
    text = b"\x0c\x13origin.example.test"
    assert text in der
    if mangled:
        der = der.replace(text, b"\x03\x13\x00rigin.example.test")
    assert (_answered._details_of(der, "h") is None) is mangled


@pytest.mark.parametrize(
    ("version", "name"),
    [
        ("2026.12.7", "LuxSwirl/2026.12.7"),
        ("", "LuxSwirl/dev"),
        ("dev", "LuxSwirl/dev"),
    ],
)
async def test_the_name_of_an_agent_with_no_version(version: str, name: str) -> None:
    ran = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from app.checks._user_agent import CHECK_USER_AGENT; print(CHECK_USER_AGENT)",
        env={**os.environ, "APP_VERSION": version},
        stdout=asyncio.subprocess.PIPE,
    )
    said, _ = await ran.communicate()
    assert said.decode().strip().splitlines()[-1] == name
