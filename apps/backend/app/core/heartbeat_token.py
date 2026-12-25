"""The address a heartbeat's job calls: a random token of its own.

All it can do is say that this one job ran or failed. It is looked up by its
digest and kept encrypted, so an editor can read the address again.
"""

import hashlib
import re
import secrets

from app.shared.own_credential import HEARTBEAT_TOKEN_PREFIX

_TOKEN = re.compile(rf"{HEARTBEAT_TOKEN_PREFIX}[0-9a-f]{{64}}")


def new_heartbeat_token() -> str:
    """A new token: 256 random bits in hex, after its prefix."""
    return HEARTBEAT_TOKEN_PREFIX + secrets.token_hex(32)


def heartbeat_digest(token: str) -> str:
    """What a token is looked up by: its SHA-256 hex digest. The token is random
    bits, not a password, so there is nothing for a slow hash to stretch."""
    return hashlib.sha256(token.encode()).hexdigest()


def is_heartbeat_token(text: str) -> bool:
    """Whether `text` has a token's form: anything else is never looked up."""
    return _TOKEN.fullmatch(text) is not None
