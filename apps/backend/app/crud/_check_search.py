"""Search over checks' names and targets.

`checks.target` is encrypted, each value under its own random IV, so SQL cannot
match it: the search reads the rows the other filters narrowed, decrypted, and
matches here. The match is a case-insensitive substring, with no wildcards.

A target is matched as the reader is shown it: with its credentials masked for an
editor or admin, cut to its scheme, host and port for anyone else. A match on more
than the reader is shown would answer whether a guess at what is hidden is right.
"""

from uuid import UUID

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.credential_mask import mask_credentials
from app.core.target_origin import target_origin
from app.schemas.check_schema import SearchText


async def search_text(
    db: AsyncSession, narrowed: Select[UUID, str, str], *, full_target: bool
) -> SearchText:
    """What a search matches of `narrowed`'s (id, display_name, target) rows: the
    masked target when `full_target` (the reader holds it), else its scheme, host
    and port."""
    shown = mask_credentials if full_target else target_origin
    rows = (await db.execute(narrowed)).all()
    return {
        check_id: ((name or "").casefold(), (shown(target) or "").casefold())
        for check_id, name, target in rows
    }


def ids_with_text(text: SearchText, search: str) -> list[UUID]:
    """The ids in `text` whose name or target holds `search`."""
    needle = search.casefold()
    return [
        check_id
        for check_id, (name, target) in text.items()
        if needle in name or needle in target
    ]


async def ids_matching_search(
    db: AsyncSession,
    narrowed: Select[UUID, str, str],
    search: str,
    *,
    full_target: bool,
) -> list[UUID]:
    """The ids among `narrowed`'s rows that match `search` (see `search_text`)."""
    return ids_with_text(
        await search_text(db, narrowed, full_target=full_target), search
    )
