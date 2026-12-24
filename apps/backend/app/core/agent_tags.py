"""What an approver was shown of an agent's tags.

A pending agent chooses its own tags and may change them with any heartbeat, and a
check placed by tag runs on it from its approval. The page that offers the approval
names the tags it showed by their digest, so an approval holds for those alone.
"""

import hashlib
import json
from collections.abc import Iterable


def tags_digest(tags: Iterable[str] | None) -> str:
    """A short name for a set of tags, whatever their order."""
    listed = json.dumps(sorted(set(tags or ())))
    return hashlib.sha256(listed.encode()).hexdigest()[:32]
