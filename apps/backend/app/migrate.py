"""Brings the database to this release: `python -m app.migrate`, once per deploy, before the
server starts on it.

With `DATABASE__APP_URL` it first makes the role that address names, as the superuser
`DATABASE__URL` names (`DatabaseRoleCoreService`), and migrates as that role, so what a
migration makes is the server's own. Without it, or where both are one address, it is
`alembic upgrade head` as `DATABASE__URL`.
"""

import asyncio
import sys

from alembic import command
from alembic.config import Config

from app.core.config import settings
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options
from app.services.core.database_role_core_service import (
    DatabaseRoleCoreService,
    DatabaseRoleRefusedError,
)
from app.services.core.schema_revision_core_service import MIGRATIONS


def upgrade(url: str) -> None:
    """`alembic upgrade head` on that database."""
    config = Config(str(MIGRATIONS.parent / "alembic.ini"))
    config.set_main_option("script_location", str(MIGRATIONS))
    # A Config reads % as its own; an address holds it before each encoded character.
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, "head")


def main() -> int:
    """Exit status 0 once the database is at this release, 1 when an address is refused."""
    configure_logging(**logging_options())
    owner, app = settings.database.url, settings.database.app_url
    if app and app != owner:
        try:
            asyncio.run(DatabaseRoleCoreService.prepare(owner, app))
        except DatabaseRoleRefusedError as refused:
            sys.stderr.write(f"The database was not migrated: {refused}\n")
            return 1
    upgrade(app or owner)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
