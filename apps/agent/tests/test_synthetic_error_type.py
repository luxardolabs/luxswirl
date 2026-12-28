"""A synthetic run that fails reports the class of the exception that failed it.

The server shows a reader who is not shown the script (a viewer) that class name
alone, so it is a field of its own (`metrics.synthetic.error_type`), set by the
agent after the script's own fields: a script cannot name it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from app.checks import synthetic as synthetic_mod
from app.checks.synthetic import SyntheticCheck

pytestmark = pytest.mark.unit


class _Tracing:
    async def start(self, **kwargs) -> None:
        return None

    async def stop(self, path: str) -> None:
        await asyncio.to_thread(Path(path).write_bytes, b"trace")


class _Page:
    def on(self, event, handler) -> None:
        return None

    async def evaluate(self, expression):
        return {}

    async def screenshot(self, **kwargs) -> bytes:
        return b"png"


class _Context:
    tracing = _Tracing()

    async def new_page(self) -> _Page:
        return _Page()


class _Session:
    async def send(self, method: str) -> dict[str, str]:
        return {"userAgent": "Chrome"}

    async def detach(self) -> None:
        return None


class _Browser:
    async def new_browser_cdp_session(self) -> _Session:
        return _Session()

    async def new_context(self, user_agent: str) -> _Context:
        return _Context()

    async def close(self) -> None:
        return None


class _Chromium:
    async def launch(self, headless: bool) -> _Browser:
        return _Browser()


class _Playwright:
    """`async_playwright()` with a browser that opens no page."""

    chromium = _Chromium()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _run(monkeypatch, script: str) -> dict:
    monkeypatch.setattr(synthetic_mod, "async_playwright", _Playwright)
    check = SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "synthetic-error-type",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": script,
        }
    )
    return await check.run()


async def test_a_script_that_raises_reports_the_exception_class(monkeypatch) -> None:
    result = await _run(
        monkeypatch, "async def run_check(page):\n    raise ValueError('bad')\n"
    )

    assert result["success"] is False
    assert result["metrics"]["synthetic"]["error_type"] == "ValueError"
    assert result["error"].startswith("Script execution failed: ValueError: bad")


async def test_a_script_that_does_not_compile_reports_the_exception_class(
    monkeypatch,
) -> None:
    result = await _run(monkeypatch, "async def run_check(page):\n  return (\n")

    assert result["metrics"]["synthetic"]["error_type"] == "SyntaxError"
    assert result["error"].startswith("Script compilation failed: SyntaxError: ")


async def test_a_script_cannot_name_the_exception_class(monkeypatch) -> None:
    result = await _run(
        monkeypatch,
        "async def run_check(page):\n"
        "    return {'status': 'failure', 'error_type': 'CorrectHorseError'}\n",
    )

    assert result["success"] is False
    assert result["metrics"]["synthetic"]["error_type"] is None


async def test_a_passing_run_reports_no_exception_class(monkeypatch) -> None:
    result = await _run(
        monkeypatch, "async def run_check(page):\n    return {'status': 'success'}\n"
    )

    assert result["success"] is True
    assert result["metrics"]["synthetic"]["error_type"] is None


NO_STATUS = "run_check() must return a dictionary with a status"


@pytest.mark.parametrize(
    ("returned", "said"),
    [
        ("{'errors': ['no chart']}", f"{NO_STATUS}: add 'status': 'success'"),
        ("{'steps': ['opened']}", f"{NO_STATUS}: add 'status': 'success'"),
        ("{'status': None}", f"{NO_STATUS}: add 'status': 'success'"),
        ("{'errors': [ValueError('odd')]}", f"{NO_STATUS}: add 'status': 'success'"),
        ("{'status': 'ok'}", f"{NO_STATUS} of 'success' or 'failure'"),
        ("{'status': True, 'errors': ['x']}", f"{NO_STATUS} of 'success' or 'failure'"),
        ("{'status': ['success']}", f"{NO_STATUS} of 'success' or 'failure'"),
    ],
)
async def test_a_result_that_does_not_say_how_it_went_fails_saying_what_to_add(
    monkeypatch, returned: str, said: str
) -> None:
    result = await _run(
        monkeypatch, f"async def run_check(page):\n    return {returned}\n"
    )

    assert result["success"] is False, "it passed by leaving its status out"
    assert (result.get("error") or "").startswith(said), result.get("error")
    assert result["synthetic_status"] == "failure"
    if "no chart" in returned:
        assert result["error"].endswith("; no chart")


async def test_errors_beside_a_success_are_kept_and_fail_nothing(monkeypatch) -> None:
    """The status is the script's word on how the run went; what it lists as errors can
    be what it met on the way."""
    result = await _run(
        monkeypatch,
        "async def run_check(page):\n"
        "    return {'status': 'success', 'errors': ['a slow widget']}\n",
    )

    assert result["success"] is True
    assert "error" not in result
    assert result["metrics"]["synthetic"]["errors"] == ["a slow widget"]


async def test_a_failure_says_what_the_script_said_alone(monkeypatch) -> None:
    result = await _run(
        monkeypatch,
        "async def run_check(page):\n"
        "    return {'status': 'failure', 'errors': ['no chart']}\n",
    )

    assert (result["success"], result["error"]) == (False, "no chart")
