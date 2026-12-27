"""A script given a secret may return what JSON cannot carry: an exception, a page's
bytes, a set. It is sent as its text, and that text holds no secret either."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.agent.result_limits import fit_result
from app.checks._secrets import GivenSecrets
from app.checks.base import BaseCheck

pytestmark = pytest.mark.unit

VALUE = "p@ss/w:rd%41+x="


class _Says:
    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


class _CannotSay:
    def __str__(self) -> str:
        raise RuntimeError(VALUE)


class _Script(BaseCheck):
    """A synthetic check whose script returned `returns`."""

    returns: Any = None

    async def run(self) -> dict[str, Any]:
        said = self.returns
        return self.create_result(
            success=True,
            steps=[said],
            artifacts=[{"type": "screenshot", "filename": "a.png", "data": b"\x89PNG"}],
            metrics={
                "synthetic": {
                    "steps": [said],
                    "errors": [said],
                    "console_errors": [said],
                    "page": {"deep": [said]},
                }
            },
        )


async def _sent(
    returns: Any, *, given: bool = True, value: str = VALUE
) -> dict[str, Any]:
    """The run's result as the reporter sends it."""
    secret = {"name": "login", "value": value, "origins": []}
    check = _Script(
        {
            "check_id": str(uuid4()),
            "name": "sign in",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "secrets": GivenSecrets([secret] if given else []),
        }
    )
    check.returns = returns
    executor = CheckExecutor(
        {"agent_id": "a"}, {}, {}, CheckSlots(1), asyncio.Queue(), {}, "r"
    )
    result = await executor.try_once(check, CheckSlots(1))
    files = result.pop("artifacts")
    assert files == ([] if given else [files[0]])
    return fit_result(result)


def _loop() -> list[Any]:
    held: list[Any] = [VALUE]
    held.append(held)
    return held


@pytest.mark.parametrize(
    "returns",
    [
        pytest.param(f"Welcome {VALUE}", id="control-text"),
        pytest.param(ValueError(f"no login with {VALUE}"), id="exception"),
        pytest.param(f"Welcome {VALUE}".encode(), id="bytes"),
        pytest.param(bytearray(VALUE.encode()), id="bytearray"),
        pytest.param({VALUE}, id="set"),
        pytest.param(_Says(f"typed {VALUE}"), id="object"),
        pytest.param({_Says(VALUE): 1}, id="object-as-a-key"),
        pytest.param({("key", VALUE): 1}, id="tuple-as-a-key"),
        pytest.param([{_CannotSay(): 1}, VALUE], id="a-key-that-cannot-say"),
        pytest.param(_loop(), id="a-list-that-holds-itself"),
    ],
)
async def test_what_a_script_returns_is_masked_as_it_is_sent(returns: Any) -> None:
    sent = json.dumps(await _sent(returns))
    assert VALUE not in sent
    assert "***" in sent


@pytest.mark.parametrize("given", [True, False])
async def test_an_object_that_cannot_say_what_it_is_costs_no_result(
    given: bool,
) -> None:
    sent = await _sent(_CannotSay(), given=given)
    assert sent["success"] is True
    assert sent["metrics"]["synthetic"]["steps"] == ["[_CannotSay]"]
    assert VALUE not in json.dumps(sent)


@pytest.mark.parametrize(
    "figure", [12345678, 12345678.0, -12345678, 1234567800, 12345678.5]
)
async def test_a_secret_of_digits_returned_as_a_figure_is_masked(figure: float) -> None:
    sent = await _sent({"pin": figure}, value="12345678")
    assert sent["metrics"]["synthetic"]["page"]["deep"] == [{"pin": "***"}]


async def test_figures_stay_what_they_are() -> None:
    sent = await _sent({"count": 3, "ok": True, "ratio": 0.5, "none": None})
    assert sent["metrics"]["synthetic"]["page"]["deep"] == [
        {"count": 3, "ok": True, "ratio": 0.5, "none": None}
    ]


async def test_masking_a_large_result_holds_up_no_other_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A site can fill the console: the agent's other checks go on meanwhile."""
    real = CheckExecutor._masked

    def slow(result: dict[str, Any], mask: Any) -> dict[str, Any]:
        time.sleep(0.5)
        return real(result, mask)

    monkeypatch.setattr(CheckExecutor, "_masked", staticmethod(slow))
    longest, last, done = 0.0, time.monotonic(), asyncio.Event()

    async def others() -> None:
        nonlocal longest, last
        while not done.is_set():
            await asyncio.sleep(0.01)
            longest, last = max(longest, time.monotonic() - last), time.monotonic()

    beside = asyncio.create_task(others())
    await _sent("a page")
    done.set()
    await beside
    assert longest < 0.4
