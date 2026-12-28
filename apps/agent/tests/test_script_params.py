"""A synthetic script is given its check's target, parameters and secrets, as many of
them as it names, and a run given a secret keeps no picture of it."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.checks import synthetic
from app.checks._secrets import GivenSecrets
from app.checks.base import CheckConfigError
from app.checks.synthetic import SyntheticCheck
from app.shared.script_params import ScriptParams

VALUE = "a-login-password-1"


class _Browser:
    """Stands in for Playwright, its browser, context, tracing and page at once: a
    script here opens nothing."""

    def __init__(self) -> None:
        self.traced = False
        self.chromium = self.tracing = self

    async def launch(self, **_: Any) -> _Browser:
        return self

    async def new_browser_cdp_session(self) -> _Browser:
        return self

    async def send(self, _: str) -> dict[str, str]:
        return {"userAgent": "Chrome"}

    async def detach(self) -> None:
        return None

    async def new_context(self, **_: Any) -> _Browser:
        return self

    async def new_page(self) -> _Browser:
        return self

    def on(self, *_: Any) -> None:
        return None

    async def evaluate(self, _: str) -> dict[str, int]:
        return {"navigationStart": 1, "loadEventEnd": 3}

    async def screenshot(self, **_: Any) -> bytes:
        return b"png"

    async def start(self, **_: Any) -> None:
        self.traced = True

    async def stop(self, path: Any) -> None:
        path.write_bytes(b"zip")

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> _Browser:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> _Browser:
    opened = _Browser()
    monkeypatch.setattr(synthetic, "async_playwright", lambda: opened)
    return opened


async def _run(script: str, **config: Any) -> dict[str, Any]:
    return await SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "s",
            "check_type": "synthetic",
            "target": "https://a.test/dash",
            "timeout": 5,
            "script_code": script,
            **config,
        }
    ).run()


def _says(signature: str, said: str) -> str:
    return (
        f"async def run_check({signature}):\n"
        f"    return {{'status': 'success', 'steps': [str({said})]}}\n"
    )


@pytest.mark.parametrize(
    ("signature", "said", "step"),
    [
        ("page", "1", "1"),
        ("page, target", "target", "https://a.test/dash"),
        ("page, target, params", "params['heading']", "Overview"),
        ("page, target, params", "params.get('none')", "None"),
        # Written before there was anything but a page.
        ("p", "p.__class__.__name__", "_Browser"),
        ("page, *rest", "len(rest)", "0"),
    ],
)
async def test_a_script_is_given_what_it_names(
    browser: _Browser, signature: str, said: str, step: str
) -> None:
    result = await _run(_says(signature, said), script_params={"heading": "Overview"})
    assert result["success"], result
    assert result["steps"] == [step]
    assert [a["type"] for a in result["artifacts"]] == ["screenshot", "trace"]


async def test_what_a_script_writes_into_its_parameters_is_gone_at_its_next_run(
    browser: _Browser,
) -> None:
    script = (
        "async def run_check(page, target, params):\n"
        "    params['seen'].append(1)\n"
        "    return {'status': 'success', 'steps': [str(len(params['seen']))]}\n"
    )
    given: dict[str, Any] = {"seen": []}
    for _ in range(2):
        assert (await _run(script, script_params=given))["steps"] == ["1"]


async def test_a_run_given_a_secret_keeps_no_screenshot_and_no_trace(
    browser: _Browser,
) -> None:
    result = await _run(
        _says("page, target, params", "len(params.secrets['login'])"),
        script_secrets=["login"],
        secrets=GivenSecrets([{"name": "login", "value": VALUE, "origins": []}]),
    )
    assert result["steps"] == [str(len(VALUE))]
    assert result["artifacts"] == []
    assert not browser.traced


async def test_a_secret_withheld_is_the_runs_failure(browser: _Browser) -> None:
    withheld = GivenSecrets(
        [{"name": "login", "refused": "It is not given to scripts"}]
    )
    with pytest.raises(CheckConfigError, match="not given to scripts"):
        await _run(
            _says("page, target, params", "1"),
            script_secrets=["login"],
            secrets=withheld,
        )


def test_the_parameters_print_without_the_secrets() -> None:
    params = ScriptParams({"a": 1}, {"login": VALUE})
    assert VALUE not in f"{params} {params!r}"
    assert "login" in repr(params)
