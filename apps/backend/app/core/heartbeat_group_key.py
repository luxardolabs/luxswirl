"""The key a group's jobs call their heartbeats with, and the names it calls them by.

It can call the heartbeats of its group and make new ones, and nothing else. As a
heartbeat's own token (`core/heartbeat_token.py`), it is looked up by its digest and kept
encrypted, so an editor can read it again.
"""

import re
import secrets

from app.core.heartbeat_token import heartbeat_digest
from app.shared.own_credential import HEARTBEAT_GROUP_KEY_PREFIX

_KEY = re.compile(rf"{HEARTBEAT_GROUP_KEY_PREFIX}[0-9a-f]{{64}}")
# Every address that starts as a group's key does is a group's: what follows is a name
# there, where a heartbeat's own token is followed by an ending.
KEY_IN_PATH = rf"{HEARTBEAT_GROUP_KEY_PREFIX}[^/]*"

# What follows a name, or a heartbeat's own token, in the address a job calls; an exit
# status is one too. No name is one, or `<key>/fail` would be a job called "fail".
ENDINGS = frozenset({"start", "fail", "log"})


def new_group_key() -> str:
    """A new key: 256 random bits in hex, after its prefix."""
    return HEARTBEAT_GROUP_KEY_PREFIX + secrets.token_hex(32)


def group_key_digest(key: str) -> str:
    """What a key is looked up by."""
    return heartbeat_digest(key)


def is_group_key(text: str) -> bool:
    """Whether `text` has a key's form: anything else is never looked up."""
    return _KEY.fullmatch(text) is not None


def is_ending(name: str) -> bool:
    """Whether a name would read as an ending of the address."""
    return name in ENDINGS or (name.isascii() and name.isdigit())
