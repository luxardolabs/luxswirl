"""What this agent tells its server it can do."""

import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SECRETS

# Set to `true` by an operator whose network between agent and server is their own.
ALLOW_PLAIN = "LUXSWIRL_ALLOW_SECRETS_OVER_HTTP"
# Reached without leaving the host: loopback, and the bundled agent's server on the
# network Compose makes for the two.
_ON_THIS_HOST = frozenset({"localhost", "127.0.0.1", "::1", "luxswirl_server"})


def takes_secrets(server_url: str) -> bool:
    """Whether what the server sends is not read on its way here. The checks list
    carries the values, and the request for it the agent's key."""
    try:
        parts = urlsplit(server_url)
        host = parts.hostname
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        or host in _ON_THIS_HOST
        or os.getenv(ALLOW_PLAIN, "").strip().lower() == "true"
    )


def agent_features(config: Mapping[str, Any]) -> list[str]:
    """The features this agent names (`app.shared.agent_protocol`)."""
    if takes_secrets(str(config.get("server_url") or "")):
        return list(AGENT_FEATURES)
    return [feature for feature in AGENT_FEATURES if feature != FEATURE_SECRETS]
