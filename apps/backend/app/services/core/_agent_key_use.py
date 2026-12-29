"""When an agent's own key was last used, noted by every request that comes with it but a
heartbeat, which writes it with the rest of what it says."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.crud.agent_crud import AgentCRUD


async def note_key_used(db: AsyncSession, agent_id: UUID) -> None:
    """Note that a request came with the agent's own key, for the pages that show when it
    last did. A request does it last, since it holds the agent's row. While another write
    holds the row it is left to the agent's next request. With authentication off no key
    is checked, and none noted."""
    if settings.security.auth_enabled:
        await AgentCRUD.note_key_used(db, agent_id, utc_now())
