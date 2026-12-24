"""An address in the agent's configuration is the one it reports; without one it
reports none, and the server records the address it sees."""

from __future__ import annotations

import pytest
from app.agent.core import LuxSwirlAgent


@pytest.mark.parametrize(
    ("extra", "reported"),
    [
        ({"ip_address": "10.0.0.7"}, "10.0.0.7"),
        ({"ip_address": "eth0"}, None),
        ({}, None),
    ],
)
def test_the_configured_address_is_reported(
    extra: dict[str, str], reported: str | None
) -> None:
    agent = LuxSwirlAgent({"server_url": "http://luxswirl_server:9000", **extra})

    assert agent.ip_address == reported
