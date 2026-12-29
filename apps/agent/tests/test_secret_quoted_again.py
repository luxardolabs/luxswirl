"""A secret quoted twice in what a run says of its failure, and a run whose words are
masked, or that has none to mask, with no thread left."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import test_process_limit as limits
import test_synthetic_error_type as browsers
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.agent.result_limits import fit_result, sendable
from app.checks import _browser_driver
from app.checks import synthetic as synthetic_mod
from app.checks.base import BaseCheck
from app.checks.synthetic import SyntheticCheck
from test_answer_is_reported_by_both import BOTH, _answers, _asking
from test_mask_of_what_a_script_and_a_site_say import _sent
from test_process_limit import cgroup
from test_request_settings import _certificate, _redirect, _secret, sites

pytestmark = pytest.mark.unit
__all__ = ["cgroup", "sites"]

VALUE = 'pa"ss-word1'
ECHO = "('refused: ' + params.secrets['s'].replace('\"', chr(92) + '\"'))"


# --- no thread left for the mask of a run that has no secret ---------------------


@contextlib.contextmanager
def _no_more_threads(refused: bool = True) -> Iterator[None]:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with pytest.MonkeyPatch.context() as patched:
        if refused:
            patched.setattr(threading.Thread, "start", refuse)
        yield


def _executor() -> CheckExecutor:
    return CheckExecutor({}, {}, {}, CheckSlots(9), asyncio.Queue(), {}, "run")


class _NoDriver:
    async def __aenter__(self) -> Any:
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    async def __aexit__(self, *exc: object) -> None:
        return None


def _plain(script: str = "pass") -> SyntheticCheck:
    return SyntheticCheck(
        limits._config("synthetic", "https://x.test", script_code=script, timeout=5)
    )


@pytest.mark.parametrize("busy", [False, True], ids=["control-idle", "busy"])
async def test_a_browser_check_at_the_process_limit_says_so(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    """The agent has one thread, which idles or writes to the disk; no other can start."""
    monkeypatch.setattr(synthetic_mod, "async_playwright", _NoDriver)
    await asyncio.to_thread(int)
    await asyncio.sleep(0.1)
    writes = asyncio.create_task(asyncio.to_thread(time.sleep, 0.5 if busy else 0))
    await asyncio.sleep(0.1)
    with _no_more_threads():
        result = await _executor().try_once(_plain(), CheckSlots(1))
    await writes
    assert result.get("error_kind") == "agent_no_process", result


@pytest.mark.parametrize("refused", [False, True], ids=["control", "no-thread"])
async def test_a_script_that_passed_passes_with_no_thread_left(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", browsers._Playwright)
    script = "async def run_check(page):\n    return {'status': 'success'}\n"
    with _no_more_threads(refused):
        result = await _executor().try_once(_plain(script), CheckSlots(1))
    assert (result["success"], result.get("error")) == (True, None)


# --- a secret the agent itself quotes a second time ------------------------------


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(f"raise RuntimeError({ECHO})", id="control-raised"),
        pytest.param(
            f"return {{'status': 'failure', 'errors': [KeyError({ECHO})]}}",
            id="control-key-error-listed",
        ),
        pytest.param(f"raise KeyError({ECHO})", id="key-error-raised"),
        pytest.param(f"raise RuntimeError('login', {ECHO})", id="two-args-raised"),
        pytest.param(
            f"return {{'status': 'failure', 'errors': [RuntimeError('login', {ECHO})]}}",
            id="two-args-listed",
        ),
        pytest.param(
            f"return {{'status': 'failure', 'errors': [{ECHO}.encode()]}}",
            id="answer-bytes-listed",
        ),
        pytest.param(
            f"return {{'status': 'failure', 'errors': [{{'e': 1}}.keys(), {{'e': {ECHO}}}.values()]}}",
            id="values-in-list",
        ),
        pytest.param(
            f"return {{'status': 'failure', 'errors': [repr(ValueError({ECHO}))]}}",
            id="the-scripts-own-repr",
        ),
    ],
)
async def test_a_secret_quoted_twice_is_masked(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", browsers._Playwright)
    check = SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "s",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": f"async def run_check(page, target, params):\n    {body}\n",
            "script_secrets": ["s"],
            "secrets": _secret(
                "https://site.example.test", value=VALUE, allow_scripts=True
            ),
        }
    )
    sent = json.loads(await _sent(check))
    assert "ss-word1" not in (sent["error"] or ""), sent["error"]
    assert "ss-word1" not in json.dumps(sent["metrics"])


# --- odd iterables ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("errors", "says"),
    [
        ("['a', 'b']", "a; b"),
        ("(1 / 0 for _ in [1])", "ZeroDivisionError"),
        ("[None]", "None"),
        ("['', '']", "; "),
        ("0", "0"),
        ("False", "False"),
        ("b'x'", "b'x'"),
    ],
)
async def test_odd_errors_end_in_a_result(
    monkeypatch: pytest.MonkeyPatch, errors: str, says: str
) -> None:
    result = await browsers._run(
        monkeypatch,
        f"async def run_check(page):\n    return {{'status': 'failure', 'errors': {errors}}}\n",
    )
    assert says in result["error"], result["error"]
    json.dumps(fit_result({k: v for k, v in result.items() if k != "artifacts"}))


async def test_a_list_that_holds_itself_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await browsers._run(
        monkeypatch,
        "async def run_check(page):\n    e = ['x']\n    e.append(e)\n"
        "    return {'status': 'failure', 'errors': e}\n",
    )
    assert "nested too deep" in result["error"]


def test_a_key_error_with_words_of_its_own_keeps_them() -> None:
    class NoSuchRowError(KeyError):
        def __str__(self) -> str:
            return f"No row {self.args[0]} in the table"

    assert sendable(KeyError("k")) == "k"
    assert sendable(NoSuchRowError("7")) == "No row 7 in the table"


def test_sets_in_a_job_result_are_lists() -> None:
    fitted = sendable({"result": {"ports": {80}, frozenset({1}): {(1, 2)}}})
    assert fitted["result"]["ports"] == [80]
    assert json.loads(json.dumps(fitted))["result"]["frozenset({1})"] == [[1, 2]]


# --- the image's own browser -------------------------------------------------------


@pytest.fixture
def chromium(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH", "/home/luxswirl/.cache/ms-playwright"
    )
    monkeypatch.setattr(_browser_driver.tempfile, "tempdir", str(tmp_path))


@pytest.mark.parametrize(
    "fails",
    [
        pytest.param("errors.append(str(e))", id="control"),
        pytest.param("errors.append(repr(e))", id="repr"),
        pytest.param("raise RuntimeError('login failed', str(e))", id="raised"),
    ],
)
async def test_a_secret_playwright_quotes_is_masked_however_it_is_told(
    sites: Callable[..., Any], chromium: None, fails: str
) -> None:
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
                f"        {fails}\n"
                "    return {'status': 'failure' if errors else 'success', 'errors': errors}\n"
            ),
            "script_secrets": ["s"],
            "secrets": _secret(origin, value=VALUE, allow_scripts=True),
        }
    )
    sent = json.loads(await _sent(check))
    assert not sent["success"]
    assert "ss-word1" not in sent["error"], sent["error"]


@pytest.mark.parametrize("refused", [False, True], ids=["control", "no-thread"])
async def test_a_run_with_a_secret_has_a_result_with_no_thread_left(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", _NoDriver)
    check = _plain()
    check.config["secrets"] = _secret("https://x.test", value=VALUE)
    with _no_more_threads(refused):
        result = await _executor().try_once(check, CheckSlots(1))
    assert result.get("error_kind") == "agent_no_process", result


@pytest.mark.parametrize(
    ("value", "said"),
    [
        pytest.param('pa"ss-word1', "json.dumps({'t': v})", id="control-text"),
        pytest.param('pa"ss-word1', "json.dumps({'t': v}).encode()", id="quote"),
        pytest.param("pa\\ss-word1", "json.dumps({'t': v}).encode()", id="backslash"),
        pytest.param("p\u00e4ss-word1", "json.dumps({'t': v}).encode()", id="umlaut"),
        pytest.param(
            'pa"ss-word1', "AssertionError(('login', json.dumps(v)))", id="assert"
        ),
        pytest.param(
            "p\u00e4'\\ss-word1",
            "json.dumps({'t': v}, ensure_ascii=False).encode()",
            id="umlaut-apostrophe-backslash",
        ),
        pytest.param(
            "p\u00e4'&ss-word1",
            "('<a href=\"/\">' + v.replace('&', '&amp;')).encode()",
            id="umlaut-apostrophe-in-a-page",
        ),
        pytest.param(
            'p\u00e4"ss-word1',
            "json.dumps(json.dumps(v, ensure_ascii=False), ensure_ascii=False)",
            id="umlaut-quote-json-in-json",
        ),
    ],
)
async def test_an_answer_that_repeats_a_secret_is_masked_as_bytes_too(
    monkeypatch: pytest.MonkeyPatch, value: str, said: str
) -> None:
    """`errors.append(await response.body())`: bytes, which the agent writes as Python does."""
    monkeypatch.setattr(synthetic_mod, "async_playwright", browsers._Playwright)
    check = _plain(
        "import json\n"
        "async def run_check(page, target, params):\n"
        "    v = params.secrets['s']\n"
        f"    return {{'status': 'failure', 'errors': [{said}]}}\n"
    )
    check.config["script_secrets"] = ["s"]
    check.config["secrets"] = _secret("https://x.test", value=value, allow_scripts=True)
    sent = json.loads(await _sent(check))
    assert "ss-word1" not in sent["error"], sent["error"]


async def test_large_errors_hold_the_loop_no_longer_than_the_result_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", browsers._Playwright)
    check = _plain(
        "async def run_check(page, target, params):\n"
        "    return {'status': 'failure', 'errors': ['<p>text</p>' * 2_000_000]}\n"
    )
    check.config["script_secrets"] = ["s"]
    check.config["secrets"] = _secret("https://x.test", value=VALUE, allow_scripts=True)
    longest = 0.0

    async def watch() -> None:
        nonlocal longest
        while True:
            at = time.monotonic()
            await asyncio.sleep(0.005)
            longest = max(longest, time.monotonic() - at)

    watching = asyncio.create_task(watch())
    result = await _executor().try_once(check, CheckSlots(1))
    watching.cancel()
    assert result["error"].startswith("<p>text")
    assert longest < 1


async def test_a_run_cut_off_while_its_errors_are_masked_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", browsers._Playwright)
    real = asyncio.to_thread
    masking = asyncio.Event()

    async def slow(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if getattr(fn, "__name__", "") == "value":
            masking.set()
            await real(time.sleep, 0.5)
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(synthetic_mod.asyncio, "to_thread", slow)
    check = _plain(
        "async def run_check(page, target, params):\n    return {'status': 'success'}\n"
    )
    check.config["script_secrets"] = ["s"]
    check.config["secrets"] = _secret("https://x.test", value=VALUE, allow_scripts=True)
    run = asyncio.create_task(_executor().try_once(check, CheckSlots(1)))
    await asyncio.wait_for(masking.wait(), 5)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run


@BOTH
@pytest.mark.parametrize("dialled", [False, True], ids=["control", "connect-to"])
async def test_a_redirect_elsewhere_reports_the_targets_own_certificate(
    sites: Callable[..., Any], tmp_path: Path, kind: type[BaseCheck], dialled: bool
) -> None:
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    own = _certificate(tmp_path / "one", "origin.example.test", days=5)
    others = _certificate(tmp_path / "two", "elsewhere.example.test", days=300)
    other = await sites(_answers(), others)
    there = f"https://127.0.0.1:{other.port}/"
    site = await sites(lambda _: _redirect(302, there), own)
    at = f"127.0.0.1:{site.port}"
    target = "https://origin.example.test/" if dialled else f"https://{at}/"
    more = {"connect_to": at} if dialled else {}
    result = await _asking(kind, target, **more).run()
    assert result["success"], result
    told = result["metrics"]["response"]["ssl_certificate"]
    assert told["subject"] == "origin.example.test"
