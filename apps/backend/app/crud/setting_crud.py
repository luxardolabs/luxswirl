"""
Setting CRUD - database queries for settings.
"""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import SettingCategory
from app.models.setting_model import Setting


class SettingCRUD:
    """Database queries for settings."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_setting(db: AsyncSession, setting: Setting) -> Setting:
        db.add(setting)
        await db.flush()
        await db.refresh(setting)
        return setting

    @staticmethod
    async def save_setting(db: AsyncSession, setting: Setting) -> Setting:
        """Write a setting's changed value; the refreshed row."""
        await db.flush()
        await db.refresh(setting)
        return setting

    @staticmethod
    async def record(
        db: AsyncSession,
        key: str,
        value: str,
        *,
        category: SettingCategory,
        display_name: str,
    ) -> None:
        """Store what the server notes for itself under `key`, over what it noted
        before: two requests at once each write it whole."""
        stored = {"value": value, "type": "string"}
        row = insert(Setting).values(
            key=key,
            category=category,
            value=stored,
            default_value=stored,
            display_name=display_name,
        )
        await db.execute(
            row.on_conflict_do_update(
                index_elements=[Setting.key],
                set_={"value": row.excluded.value, "updated_at": func.now()},
            )
        )

    @staticmethod
    async def get_by_key(db: AsyncSession, key: str) -> Setting | None:
        result = await db.execute(select(Setting).where(Setting.key == key))
        return result.scalar_one_or_none()

    @staticmethod
    async def list_all(db: AsyncSession) -> Sequence[Setting]:
        # unbounded-reads: the settings catalogue (one row per default)
        result = await db.execute(select(Setting).order_by(Setting.key))
        return result.scalars().all()

    @staticmethod
    async def list_by_category(db: AsyncSession, category: str) -> Sequence[Setting]:
        result = await db.execute(
            select(Setting).where(Setting.category == category).order_by(Setting.key)
        )
        return result.scalars().all()
