"""Search over checks' names and targets.

`checks.target` is encrypted, each value under its own random IV, so SQL cannot
match it: the search reads the rows the other filters narrowed, and decrypts and
matches them here. The match is a case-insensitive substring, with no wildcards.
Both run in a worker thread: 30,000 checks take a third of a second, which on the
event loop every other request would wait out.

A target is matched as the reader is shown it: with its credentials masked for an
editor or admin, cut to its scheme, host and port for anyone else. A match on more
than the reader is shown would answer whether a guess at what is hidden is right.
"""

import asyncio
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, String, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encrypted_types import decrypted_text
from app.core.target_origin import target_origin
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import SearchText
from app.shared.credential_mask import mask_credentials

# A check's id, its name and its target as stored, encrypted.
type _Row = tuple[UUID, str, str]


async def _stored_rows(
    db: AsyncSession, conditions: Sequence[ColumnElement[bool]]
) -> list[_Row]:
    """The checks that `conditions`, on a check or its agent, narrow."""
    # Read as plain text, or each target would be decrypted on the event loop.
    # unbounded-reads: SQL cannot match an encrypted target: every narrowed row is read
    rows = await db.execute(
        select(Check.id, Check.display_name, type_coerce(Check.target, String))
        .join(Agent, Check.agent_id == Agent.id)
        .where(*conditions)
    )
    return [(check_id, name, target) for check_id, name, target in rows]


def _as_shown(rows: Sequence[_Row], *, full_target: bool) -> SearchText:
    """Each row's name and target as the search matches them."""
    shown = mask_credentials if full_target else target_origin
    return {
        check_id: (
            (name or "").casefold(),
            (shown(decrypted_text(target)) or "").casefold(),
        )
        for check_id, name, target in rows
    }


def _with_text(text: SearchText, search: str) -> list[UUID]:
    needle = search.casefold()
    return [
        check_id
        for check_id, (name, target) in text.items()
        if needle in name or needle in target
    ]


async def search_text(
    db: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    *,
    full_target: bool,
) -> SearchText:
    """What a search matches of the checks `conditions` narrow: the masked target when
    `full_target` (the reader holds it), else its scheme, host and port."""
    rows = await _stored_rows(db, conditions)
    return await asyncio.to_thread(_as_shown, rows, full_target=full_target)


async def ids_with_text(text: SearchText, search: str) -> list[UUID]:
    """The ids in `text` whose name or target holds `search`."""
    return await asyncio.to_thread(_with_text, text, search)


async def ids_matching_search(
    db: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    search: str,
    *,
    full_target: bool,
) -> list[UUID]:
    """The ids of the checks `conditions` narrow that match `search` (see
    `search_text`)."""
    text = await search_text(db, conditions, full_target=full_target)
    return await ids_with_text(text, search)
