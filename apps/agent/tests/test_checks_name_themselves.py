"""An http, json or browser check says it is LuxSwirl's, so a site can leave it out of
its statistics; no request names the library that sends it."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.checks import _browser_driver
from app.checks.base import BaseCheck
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.checks.synthetic import SyntheticCheck
from test_request_settings import _check, _redirect, sites

pytestmark = pytest.mark.unit
__all__ = ["sites"]

NAME = f"LuxSwirl/{os.getenv('APP_VERSION') or 'dev'}"
BOTH = pytest.mark.parametrize("kind", [HTTPCheck, JSONCheck], ids=["http", "json"])


def _said(asked: str) -> str:
    (value,) = re.findall(r"(?im)^user-agent: (.*?)\r$", asked)
    return str(value)


def _asking(kind: type[BaseCheck], target: str, **config: Any) -> BaseCheck:
    query = {"json_path": "ok", "expected_value": "yes"} if kind is JSONCheck else {}
    return _check(kind, target, **{**query, **config})


@BOTH
async def test_a_request_is_sent_under_luxswirls_name(
    sites: Callable[..., Any], kind: type[BaseCheck]
) -> None:
    site = await sites(lambda _: '{"ok": "yes"}')
    result = await _asking(kind, f"http://127.0.0.1:{site.port}/").run()

    assert result["success"], result
    assert _said(site.asked[0]) == NAME
    assert not re.search("httpx|python", site.asked[0], re.IGNORECASE), site.asked[0]


@BOTH
@pytest.mark.parametrize("header", ["User-Agent", "user-agent"])
async def test_the_checks_own_user_agent_wins_at_its_own_address_alone(
    sites: Callable[..., Any], kind: type[BaseCheck], header: str
) -> None:
    other = await sites(lambda _: '{"ok": "yes"}')
    site = await sites(lambda _: _redirect(302, f"http://127.0.0.1:{other.port}/"))
    result = await _asking(
        kind, f"http://127.0.0.1:{site.port}/", headers={header: "Mozilla/5.0 own"}
    ).run()

    assert result["success"], result
    assert _said(site.asked[0]) == "Mozilla/5.0 own"
    assert _said(other.asked[0]) == NAME


async def test_a_browser_keeps_its_own_name_and_adds_luxswirls(
    sites: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the image's own Chromium: in what is sent, by the page and by the script's own
    requests, and in what the page's scripts read."""
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH", "/home/luxswirl/.cache/ms-playwright"
    )
    monkeypatch.setattr(_browser_driver.tempfile, "tempdir", str(tmp_path))
    site = await sites(
        lambda _: (
            "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nok"
        )
    )
    result = await SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "browser",
            "check_type": "synthetic",
            "target": f"http://127.0.0.1:{site.port}/page",
            "timeout": 60,
            "script_code": (
                "async def run_check(page, target):\n"
                "    await page.goto(target)\n"
                "    read = await page.evaluate('navigator.userAgent')\n"
                "    await page.request.get(target + '-api')\n"
                "    return {'status': 'success', 'read': read}\n"
            ),
        }
    ).run()

    assert result["success"], result.get("error")
    read = result["metrics"]["synthetic"]["read"]
    assert re.fullmatch(
        rf"Mozilla/5\.0 .*Chrome/[\d.]+ Safari/[\d.]+ {re.escape(NAME)}", read
    ), read
    by_path = {asked.split(" ", 2)[1]: _said(asked) for asked in site.asked}
    assert (by_path["/page"], by_path["/page-api"]) == (read, read)
    page = next(asked for asked in site.asked if " /page " in asked)
    assert 'Chrome";v=' in page, "the browser's client hints are gone"
