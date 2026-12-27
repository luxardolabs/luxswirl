"""What a script returns, and a site repeats, holds no secret in any form the docs name."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.agent.result_limits import fit_result
from app.checks import synthetic as synthetic_mod
from app.checks._secrets import GivenSecrets
from app.checks.base import BaseCheck
from app.checks.http import HTTPCheck
from app.checks.synthetic import SyntheticCheck
from test_request_settings import _check, _secret, sites
from test_synthetic_error_type import _Playwright

pytestmark = pytest.mark.unit
__all__ = ["sites"]


async def _sent(check: BaseCheck) -> str:
    """The result as the agent sends it to the server."""
    executor = CheckExecutor(
        {"agent_id": "a"}, {}, {}, CheckSlots(1), asyncio.Queue(), {}, "r"
    )
    result = await executor.try_once(check, CheckSlots(1))
    artifacts = {k: v for k, v in result.items() if k != "artifacts"}
    return json.dumps(fit_result(artifacts), ensure_ascii=False)


@pytest.mark.parametrize(
    "said",
    [
        pytest.param("params.secrets['s']", id="control-text"),
        pytest.param("[params.secrets['s']]", id="control-list"),
        pytest.param("params.secrets['s'].encode()", id="bytes"),
        pytest.param("ValueError('no ' + params.secrets['s'])", id="exception"),
        pytest.param("{params.secrets['s']}", id="set"),
    ],
)
async def test_what_a_script_returns_holds_no_value(
    monkeypatch: pytest.MonkeyPatch, said: str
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
                f"    return {{'status': 'failure', 'detail': {said}}}\n"
            ),
            "script_secrets": ["s"],
            "secrets": GivenSecrets(
                [{"name": "s", "value": "canary-value-77", "origins": []}]
            ),
        }
    )
    sent = await _sent(check)
    assert "detail" in sent, sent
    assert "canary-value-77" not in sent, sent


@pytest.mark.parametrize(
    ("value", "written"),
    [
        pytest.param("pa&ss-word1", "pa\\u0026ss-word1", id="control-dotnet-amp"),
        pytest.param('pa"ss-word1', 'pa\\"ss-word1', id="control-json-quote"),
        pytest.param('pa"ss-word1', "pa\\u0022ss-word1", id="dotnet-quote"),
        pytest.param("k3y+pass/w0rd", "k3y&#43;pass/w0rd", id="go-html-plus"),
        pytest.param("pa'ss-word1", "pa&#39;ss-word1", id="control-html-quote"),
        pytest.param("pa'ss-word1", "pa&#039;ss-word1", id="php-html-quote"),
        pytest.param("pa~ss/word1", "pa~ss%2Fword1", id="control-url-tilde"),
        pytest.param("pa~ss/word1", "pa%7Ess%2Fword1", id="java-url-tilde"),
    ],
)
async def test_a_kept_answer_that_repeats_the_header_holds_no_value(
    sites: Callable[..., Any], value: str, written: str
) -> None:
    def echo(asked: str) -> str:
        assert value in asked
        return f"refused: token {written} is not valid"

    site = await sites(echo)
    origin = f"http://127.0.0.1:{site.port}"
    check = _check(
        HTTPCheck,
        origin,
        headers={"X-Token": "{{secret:s}}"},
        secrets=_secret(origin, value=value),
        keep_failed_answer=True,
        assertions=[{"on": "body", "op": "contains", "value": "welcome"}],
    )
    sent = json.loads(await _sent(check))
    assert not sent["success"], sent
    assert sent["response_data"] == "refused: token *** is not valid"


def _script_check(body: str, *, secret: bool = True) -> SyntheticCheck:
    given = [{"name": "s", "value": "canary-value-77", "origins": []}]
    return SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "s",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": "async def run_check(page, target, params):\n" + body,
            "script_secrets": ["s"] if secret else [],
            "secrets": GivenSecrets(given if secret else []),
        }
    )


_V = "    v = params.secrets['s']\n"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            _V + "    return {'status': 'failure', v: 1, 'detail': 1}\n",
            id="control-text-key",
        ),
        pytest.param(
            _V + "    return {'status': 'failure', 'detail': {v.encode(): 1}}\n",
            id="bytes-key",
        ),
        pytest.param(
            _V + "    return {'status': 'failure', 'detail': {(v, 1): 1}}\n",
            id="tuple-key",
        ),
        pytest.param(
            _V + "    return {'status': 'failure', v.encode(): 1, 'detail': 1}\n",
            id="bytes-field",
        ),
        pytest.param(
            _V + "    return {'status': v.encode(), 'detail': 1}\n", id="bytes-status"
        ),
        pytest.param(
            _V
            + "    return {'status': 'success', 'steps': [v.encode()], 'detail': 1}\n",
            id="bytes-step",
        ),
    ],
)
async def test_neighbours_hold_no_value(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", _Playwright)
    sent = await _sent(_script_check(body))
    assert "detail" in sent, sent
    assert "canary-value-77" not in sent, sent


_CYCLE = "    a = [1]\n    a.append(a)\n    return {'status': 'success', 'detail': a}\n"
_RAISES = (
    "    class Odd:\n"
    "        def __str__(self):\n"
    "            raise ValueError('odd')\n"
    "    return {'status': 'success', 'detail': Odd()}\n"
)


@pytest.mark.parametrize("secret", [False, True], ids=["no-secret", "with-secret"])
@pytest.mark.parametrize("body", [_CYCLE, _RAISES], ids=["cycle", "raising-str"])
async def test_an_odd_object_costs_no_result(
    monkeypatch: pytest.MonkeyPatch, body: str, secret: bool
) -> None:
    monkeypatch.setattr(synthetic_mod, "async_playwright", _Playwright)
    sent = await _sent(_script_check(body, secret=secret))
    assert "detail" in sent, sent[:300]
