"""What http, json and browser checks report, and call themselves, at the edges: no thread
left, a host in its own letters, a script's errors of any kind, a page's workers."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.checks import _browser_driver, _lookups
from app.checks import synthetic as synthetic_mod
from app.checks.base import BaseCheck
from app.checks.json import JSONCheck
from app.checks.synthetic import SyntheticCheck
from app.shared import ssrf
from test_answer_is_reported_by_both import BOTH, _answers, _asking
from test_checks_name_themselves import NAME, _said
from test_mask_of_what_a_script_and_a_site_say import _sent
from test_request_settings import _certificate, _check, _secret, sites
from test_synthetic_error_type import _Playwright, _run

pytestmark = pytest.mark.unit
__all__ = ["sites"]


@pytest.fixture
def tls(tmp_path: Path) -> ssl.SSLContext:
    return _certificate(tmp_path, "origin.example.test", days=5)


class _NoThreads:
    def submit(self, *_: object, **__: object) -> None:
        raise RuntimeError("can't start new thread")


@BOTH
@pytest.mark.parametrize(
    ("threads", "secure"),
    [(True, True), (False, False), (False, True)],
    ids=["control", "none-left-no-certificate", "none-left"],
)
async def test_no_thread_for_the_certificate_does_not_fail_a_passing_check(
    sites: Callable[..., Any],
    tls: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
    kind: type[BaseCheck],
    threads: bool,
    secure: bool,
) -> None:
    site = await sites(_answers(), tls if secure else None)
    if not threads:
        monkeypatch.setattr(_lookups, "TARGET_LOOKUPS", _NoThreads())
    scheme = "https" if secure else "http"
    sent = json.loads(await _sent(_asking(kind, f"{scheme}://127.0.0.1:{site.port}/")))
    assert len(site.asked) == 1, "the target was asked, and answered"
    assert (sent["success"], sent.get("error")) == (True, None)


@BOTH
@pytest.mark.parametrize("host", ["strasse.test", "straße.test"])
async def test_the_certificate_is_of_the_host_that_was_asked(
    sites: Callable[..., Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: type[BaseCheck],
    host: str,
) -> None:
    """Two registrable names: `strasse.test`, and `straße.test` (xn--strae-oqa.test)."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = _certificate(tmp_path / "a", "strasse.test", days=5)
    sharp = _certificate(tmp_path / "b", "xn--strae-oqa.test", days=300)
    site = await sites(_answers(), sharp)

    async def _serve(_r: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        body = '{"ok": "yes"}'
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode()
        )
        await writer.drain()
        writer.close()

    other = await asyncio.start_server(_serve, "127.0.0.2", site.port, ssl=plain)
    where = {"strasse.test": "127.0.0.2", "xn--strae-oqa.test": "127.0.0.1"}
    looked_up: list[str] = []

    def resolve(name: str, **_: object) -> list[str]:
        # As socket.getaddrinfo puts a str on the wire.
        wire = name.encode("idna").decode()
        looked_up.append(f"{name} -> {wire}")
        return [where[wire]]

    monkeypatch.setattr(ssrf, "allowed_addresses", resolve)
    try:
        result = await _asking(kind, f"https://{host}:{site.port}/").run()
    finally:
        other.close()
        other.close_clients()
    assert result["success"], result
    asked = "strasse.test" if host == "strasse.test" else "xn--strae-oqa.test"
    told = result["metrics"]["response"]["ssl_certificate"]
    assert told["subject"] == asked, looked_up


@pytest.mark.parametrize(
    ("returned", "passes", "error"),
    [
        ("{'status': 'failure', 'errors': ['Login failed']}", False, "Login failed"),
        ("{'status': 'failure', 'errors': 'Login failed'}", False, "Login failed"),
        ("{'status': 'success', 'errors': []}", True, None),
        ("{'status': 'success', 'errors': None}", True, None),
        ("{'status': 'failure', 'errors': None}", False, None),
        ("{'status': 'failure', 'errors': ValueError('x')}", False, "x"),
        ("{'status': 'failure', 'errors': ('a', 'b')}", False, "a; b"),
    ],
    ids=["list", "text", "pass", "none-pass", "none-fail", "exception", "tuple"],
)
async def test_errors_of_another_kind(
    monkeypatch: pytest.MonkeyPatch, returned: str, passes: bool, error: str | None
) -> None:
    result = await _run(
        monkeypatch, f"async def run_check(page):\n    return {returned}\n"
    )
    assert (result["success"], result.get("error")) == (passes, error)


@BOTH
async def test_a_redirect_back_to_the_first_host(
    sites: Callable[..., Any], kind: type[BaseCheck]
) -> None:
    ports: dict[str, int] = {}
    first = await sites(
        lambda asked: (
            _moved(f"http://127.0.0.1:{ports['other']}/")
            if asked.startswith("GET / ")
            else '{"ok": "yes"}'
        )
    )
    other = await sites(lambda _: _moved(f"http://127.0.0.1:{first.port}/back"))
    ports["other"] = other.port
    result = await _check(
        kind,
        f"http://127.0.0.1:{first.port}/",
        headers={"uSER-aGENT": "Own/1"},
        **({"json_path": "ok", "expected_value": "yes"} if kind is JSONCheck else {}),
    ).run()
    assert result["success"], result
    names = [_said(each) for each in (*first.asked, *other.asked)]
    assert names == ["Own/1", NAME, NAME]


def _moved(to: str) -> str:
    return f"HTTP/1.1 302 Moved\r\nLocation: {to}\r\nContent-Length: 0\r\n\r\n"


PAGE = """<html><script>
async function all() {
  await fetch('/before');
  await navigator.serviceWorker.register('/sw.js');
  await navigator.serviceWorker.ready;
  open('/popup');
  const f = document.createElement('iframe');
  f.src = location.href.replace('127.0.0.1', 'localhost').replace('/page', '/frame');
  document.body.append(f);
  const w = new Worker('/worker.js');
  const worker = await new Promise(r => w.onmessage = e => r(e.data));
  const s = new SharedWorker('/shared.js');
  const shared = await new Promise(r => { s.port.onmessage = e => r(e.data); s.port.start(); });
  return {worker, shared};
}
</script>ok</html>"""
FILES = {
    "/page": ("text/html", PAGE),
    "/second": ("text/html", "second"),
    "/sw.js": (
        "text/javascript",
        "self.addEventListener('install', e => { self.skipWaiting();"
        "e.waitUntil(caches.open('v').then(c => c.addAll(['/home']))); });"
        "self.addEventListener('activate', e => e.waitUntil(clients.claim()));"
        "self.addEventListener('fetch', e => e.respondWith(fetch(e.request)));",
    ),
    "/worker.js": ("text/javascript", "postMessage(navigator.userAgent)"),
    "/shared.js": (
        "text/javascript",
        "onconnect = e => e.ports[0].postMessage(navigator.userAgent)",
    ),
}
HINTS = (
    "() => navigator.userAgentData.getHighEntropyValues(['architecture','bitness',"
    "'fullVersionList','model','platformVersion','uaFullVersion','wow64'])"
)


async def _browse(
    sites: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    script: str,
) -> tuple[dict[str, Any], Any]:
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH", "/home/luxswirl/.cache/ms-playwright"
    )
    monkeypatch.setattr(_browser_driver.tempfile, "tempdir", str(tmp_path))

    def answer(asked: str) -> str:
        kind, body = FILES.get(asked.split(" ", 2)[1], ("text/plain", "none"))
        return (
            f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n{body}"
        )

    site = await sites(answer)
    result = await SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "browser",
            "check_type": "synthetic",
            "target": f"http://127.0.0.1:{site.port}",
            "timeout": 60,
            "script_code": script,
        }
    ).run()
    assert result["success"], result.get("error")
    return result["metrics"]["synthetic"], site


async def test_a_page_is_named_but_for_its_service_and_shared_workers(
    sites: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    read, site = await _browse(
        sites,
        monkeypatch,
        tmp_path,
        "async def run_check(page, target):\n"
        "    await page.goto(target + '/page')\n"
        "    said = await page.evaluate('all()')\n"
        "    await page.goto(target + '/second')\n"
        "    return {'status': 'success', 'said': said}\n",
    )
    asked = {a.split(" ", 2)[1]: _said(a) for a in site.asked}
    unnamed = {
        path: name
        for path, name in {**asked, **read["said"]}.items()
        if NAME not in name
    }
    assert asked["/page"].endswith(NAME)
    assert asked["/before"].endswith(NAME)
    # The two the browser asks outside any page, as the guide says.
    assert set(unnamed) == {"/sw.js", "shared"}, unnamed


async def test_the_client_hints_are_as_they_were(
    sites: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    read, site = await _browse(
        sites,
        monkeypatch,
        tmp_path,
        "async def run_check(page, target):\n"
        "    await page.goto(target + '/second')\n"
        f"    named = await page.evaluate({HINTS!r})\n"
        "    context = await page.context.browser.new_context()\n"
        "    plain_page = await context.new_page()\n"
        "    await plain_page.goto(target + '/second')\n"
        f"    plain = await plain_page.evaluate({HINTS!r})\n"
        "    return {'status': 'success', 'named': named, 'plain': plain}\n",
    )
    assert read["named"] == read["plain"]
    sent = [
        sorted(re.findall(r"(?im)^(sec-ch-[^\r]*)\r$", asked))
        for asked in site.asked
        if " /second " in asked
    ]
    assert sent[0] == sent[1], sent


@pytest.mark.parametrize(
    "errors", ["[text]", "text"], ids=["control-list", "text-itself"]
)
async def test_a_secret_in_an_errors_text_is_masked(
    monkeypatch: pytest.MonkeyPatch, errors: str
) -> None:
    """`'errors': str(e)`, where the exception quotes what the script typed."""
    monkeypatch.setattr(synthetic_mod, "async_playwright", _Playwright)
    value = "hunter2-correct-horse"
    check = SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "s",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": (
                "async def run_check(page, target, params):\n"
                "    try:\n"
                "        raise ValueError('refused ' + params.secrets['s'])\n"
                "    except Exception as e:\n"
                "        text = str(e)\n"
                f"        return {{'status': 'failure', 'errors': {errors}}}\n"
            ),
            "script_secrets": ["s"],
            "secrets": _secret(
                "https://site.example.test", value=value, allow_scripts=True
            ),
        }
    )
    told = json.loads(await _sent(check))["metrics"]["synthetic"]["errors"]
    assert value not in "".join(told), told
