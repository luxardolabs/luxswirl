"""A str_enum column refuses a string outside its enum when it is written.

SQLAlchemy's Enum writes an unknown string as is by default, and every later
ORM read of that row raises LookupError: one bad write became a 500 on every
page that loads the row. `str_enum` sets validate_strings, so the write itself
is refused and nothing reaches the table.
"""

from __future__ import annotations

import pytest
from app.models.agent_model import Agent
from app.models.enum_model import AgentStatus
from fixtures.factories import make_agent
from sqlalchemy import select
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_a_string_outside_the_enum_is_refused_at_write(db: AsyncSession) -> None:
    agent = make_agent()
    # A plain str where the model types the enum: what an untyped form field or
    # a str DTO field hands the ORM. setattr, because the annotation forbids it.
    setattr(agent, "status", "not-a-status")
    db.add(agent)

    with pytest.raises(StatementError) as refused:
        await db.flush()

    assert isinstance(refused.value.orig, LookupError)


async def test_a_member_value_as_a_plain_string_is_written(db: AsyncSession) -> None:
    """The member's value as a str is still a member: validation refuses only
    strings outside the enum."""
    agent = make_agent()
    setattr(agent, "status", "online")
    db.add(agent)
    await db.flush()

    stored = (
        await db.execute(select(Agent.status).where(Agent.id == agent.id))
    ).scalar_one()
    assert stored is AgentStatus.ONLINE
