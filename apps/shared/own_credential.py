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
HEARTBEAT_TOKEN_PREFIX = "luxswirl_hb_"
HEARTBEAT_GROUP_KEY_PREFIX = "luxswirl_hg_"
API_TOKEN_PREFIX = "lsw_"

OWN_CREDENTIAL_PREFIXES = (
    AGENT_KEY_PREFIX,
    METRICS_TOKEN_PREFIX,
    REGISTRATION_KEY_PREFIX,
    RECOVERY_SECRET_PREFIX,
    HEARTBEAT_TOKEN_PREFIX,
    HEARTBEAT_GROUP_KEY_PREFIX,
    API_TOKEN_PREFIX,
)

# What the makers have written after each prefix, in every release: 32 lower-case hex
# characters for an agent key and a registration key, 64 for a recovery secret, a
# heartbeat's token and a heartbeat group's key, 48 for a metrics token, 43 URL-safe ones
# for an API token.
#
# An ordinary name can start as the last two do (`luxswirl_metrics_daily`,
# `lsw_platform_documentation`), so those are told from it by shape. A whole one always
# reads as one. One cut short does from its first 16 characters on: a metrics token's hex
# (a name with a date in it holds fewer), an API token's when a capital is among them, as
# it is in all but 1 in 4,000 cut at 16 and fewer the longer the cut. A shorter piece is
# shown: it leaves over 128 bits of either unknown, and the token list itself shows a
# token's first 8. The others name nothing else, so they are read at any length.
_OWN_CREDENTIAL = re.compile(
    rf"(?:{AGENT_KEY_PREFIX}|{REGISTRATION_KEY_PREFIX}|{RECOVERY_SECRET_PREFIX}"
    rf"|{HEARTBEAT_TOKEN_PREFIX}|{HEARTBEAT_GROUP_KEY_PREFIX})[\w-]++"
    rf"|{METRICS_TOKEN_PREFIX}[0-9A-Fa-f]{{16}}[\w-]*+"
    rf"|{API_TOKEN_PREFIX}(?:[\w-]{{43,}}+|(?=[a-z0-9_-]*+[A-Z])[\w-]{{16,}}+)"
    # A recovery reset's temporary password: 20 URL-safe characters, a capital among
    # them in all but 1 in 30,000. Never read cut short: words follow it too often.
    r"|recovery-(?=[a-z0-9_-]{0,19}[A-Z])[A-Za-z0-9_-]{20}(?![\w-])"
)


def mask_own_credentials(text: str) -> str:
    """`text` with each credential LuxSwirl issued replaced by `***`."""
    return _OWN_CREDENTIAL.sub("***", text)
