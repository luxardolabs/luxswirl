"""`LUXSWIRL_IP_ADDRESS` names the address the agent reports, for an install whose
container sees only its own; registration reports what the heartbeat does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import httpx
import pytest
from app.agent import registration as registration_module
from app.agent.credentials import AgentCredentials
from app.agent.registration import AgentRegistration

# The defaults are read once, as the module loads, so each case loads it afresh.
_READ = """
import json
from app.shared.config import get_config
print(json.dumps(get_config("agent").get("ip_address")))
"""


def _configured(**environment: str) -> object:
    inherited = {k: v for k, v in os.environ.items() if k != "LUXSWIRL_IP_ADDRESS"}
    done = subprocess.run(
        [sys.executable, "-c", _READ],
        env={**inherited, **environment},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_environment_names_the_address() -> None:
    assert _configured(LUXSWIRL_IP_ADDRESS="192.168.7.20") == "192.168.7.20"
    assert not _configured()


@pytest.mark.parametrize(
    ("configured", "sent"),
    [("192.168.7.20", "192.168.7.20"), ("", None), ("eth0", None), (None, None)],
)
async def test_registration_sends_only_an_address(
    configured: str | None,
    sent: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    bodies: list[dict[str, Any]] = []

    def _refuse(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(503)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_refuse))
    monkeypatch.setattr(registration_module, "server_client", lambda: client)
    registration = AgentRegistration(
        {
            "server_url": "http://luxswirl_server:9000",
            "auth_key": "k",
            "ip_address": configured,
        },
        AgentCredentials(str(tmp_path / "agent_credentials.json")),
    )

    await registration.register_with_server()

    assert [body["ip_address"] for body in bodies] == [sent]
