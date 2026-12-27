"""Runs browsers in the agent's own container, as its synthetic checks do, and finds none of
their processes there afterwards, alive or dead: each one left counts against the container's
process limit, until no check can start a process."""

import asyncio
import time
from uuid import uuid4

import psutil
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks.synthetic import SyntheticCheck

DRAWS = """
async def run_check(page):
    await page.set_content("<p id=text>drawn</p>")
    assert await page.inner_text("#text") == "drawn"
    return {"status": "success"}
"""
HANGS = """
async def run_check(page):
    await page.evaluate("() => { while (true) {} }")
"""


async def run(script: str, timeout: float) -> dict:
    check = SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "install-test",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": script,
            "timeout": timeout,
        }
    )
    slots = CheckSlots(1)
    executor = CheckExecutor({}, {}, {}, slots, asyncio.Queue(), {}, "install-test")
    return await executor.try_once(check, slots)


def left() -> list[str]:
    """The browsers' and their drivers' processes, by name and state."""
    found = []
    for each in psutil.process_iter(["name", "status"]):
        name = each.info["name"] or ""
        if name.startswith(("chrome", "node")):
            found.append(f"{name} ({each.info['status']})")
    return found


async def main() -> None:
    for _ in range(3):
        result = await run(DRAWS, 60)
        assert result["success"], result["error"]
    # Cut off while its page hangs, and while its browser still starts.
    for script, timeout in ((HANGS, 5), (DRAWS, 0.05), (DRAWS, 0.2)):
        result = await run(script, timeout)
        assert not result["success"], f"not cut off after {timeout} s"
    until = time.monotonic() + 10
    while left() and time.monotonic() < until:
        await asyncio.sleep(0.2)
    assert not left(), f"left behind: {left()}"


asyncio.run(main())
