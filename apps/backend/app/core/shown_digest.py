"""What a page showed, named so an action holds for that alone.

A set can change between the page and the click: a pending agent changes its tags, a
check goes down as another recovers. The page posts the digest of the set it showed,
and the action goes on only while the set still has it.
"""

import hashlib
import json
from collections.abc import Iterable


def shown_digest(values: Iterable[str]) -> str:
    """A short name for a set of values, whatever their order."""
    listed = json.dumps(sorted(set(values)))
    return hashlib.sha256(listed.encode()).hexdigest()[:32]
