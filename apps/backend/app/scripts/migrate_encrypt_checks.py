"""
One-time migration script to encrypt existing check data.

Loads all checks of the server's configured database through the ORM and re-saves
them, triggering automatic encryption of target, check_config, and
connection_string_encrypted fields.
"""

import asyncio

from app.db.database import worker_session
from app.models.check_model import Check
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService
from sqlalchemy import select
from sqlalchemy.orm import attributes


async def migrate_checks() -> None:
    """Load and re-save all checks to trigger encryption."""
    async with worker_session() as session:
        # Re-saving encrypts under the key configured now: refuse first if it
        # cannot read what is already stored.
        await FieldEncryptionCoreService.require_readable(session)
        # Load all checks
        result = await session.execute(select(Check))
        checks = result.scalars().all()

        print(f"Found {len(checks)} checks to migrate")

        for check in checks:
            # Force SQLAlchemy to detect changes by explicitly flagging fields as modified
            # This will trigger UPDATE and call the TypeDecorator's process_bind_param
            attributes.flag_modified(check, "target")
            if check.check_config is not None:
                attributes.flag_modified(check, "check_config")
            if check.connection_string_encrypted is not None:
                attributes.flag_modified(check, "connection_string_encrypted")

    # Printed only after the transaction committed.
    print(f"Successfully encrypted {len(checks)} checks")


if __name__ == "__main__":
    print("Starting check encryption migration...")
    asyncio.run(migrate_checks())
    print("Migration complete!")
