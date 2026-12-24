"""The credentials LuxSwirl itself issues, each known by its prefix wherever it sits.

The makers write these prefixes and the masks read them (the log redactor, the MCP
audit, `mask_credentials`), so a credential of a new kind is masked everywhere once
its prefix is here.
"""

from __future__ import annotations

import re

AGENT_KEY_PREFIX = "luxswirl_ak_"
METRICS_TOKEN_PREFIX = "luxswirl_metrics_"
REGISTRATION_KEY_PREFIX = "luxswirl_rk_"
RECOVERY_SECRET_PREFIX = "luxswirl_rs_"
API_TOKEN_PREFIX = "lsw_"

OWN_CREDENTIAL_PREFIXES = (
    AGENT_KEY_PREFIX,
    METRICS_TOKEN_PREFIX,
    REGISTRATION_KEY_PREFIX,
    RECOVERY_SECRET_PREFIX,
    API_TOKEN_PREFIX,
)

# An API token's prefix is short enough to start an ordinary word (`lsw_docs`), and the
# token list shows a token's first characters, so it is one only with a token's length
# behind it (they are 43 characters). The others are read at any length.
_OWN_CREDENTIAL = re.compile(
    rf"(?:{AGENT_KEY_PREFIX}|{METRICS_TOKEN_PREFIX}|{REGISTRATION_KEY_PREFIX}"
    rf"|{RECOVERY_SECRET_PREFIX})[\w-]++|{API_TOKEN_PREFIX}[\w-]{{16,}}+"
)


def mask_own_credentials(text: str) -> str:
    """`text` with each credential LuxSwirl issued replaced by `***`."""
    return _OWN_CREDENTIAL.sub("***", text)
