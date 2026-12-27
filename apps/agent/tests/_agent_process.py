"""Runs `python -m app.main` with the agent's data directory where a test wants it: the
image fixes it at /app/data, which a test's process cannot write."""

from __future__ import annotations

import os
import runpy
from pathlib import Path

from app.agent import credentials, heartbeat

if __name__ == "__main__":
    data = Path(os.environ["AGENT_TEST_DATA"])
    init = credentials.AgentCredentials.__init__
    init.__defaults__ = (str(data / "agent_credentials.json"),)
    heartbeat.HEALTH_FILE = data / "agent_health"
    runpy.run_module("app.main", run_name="__main__", alter_sys=True)
