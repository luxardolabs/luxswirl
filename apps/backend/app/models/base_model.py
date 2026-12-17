"""
Base models and mixins for SQLAlchemy models.

Provides common patterns and utilities for all database models.
"""

import re
from datetime import datetime
from enum import Enum, StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Dialect, Integer, MetaData, String, Uuid, inspect
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column
from sqlalchemy.sql import func
from sqlalchemy.types import TypeDecorator


def str_enum[EnumT: Enum](enum_cls: type[EnumT], length: int) -> SqlEnum:
    """A VARCHAR column that stores a StrEnum's ``.value`` (not the member name)
    and reads it back as the enum.

    No native Postgres enum and no CHECK constraint — the column is a plain
    VARCHAR — so adding an enum member stays a one-line enum edit, never a
    database migration. ``values_callable`` is the non-obvious-but-required bit:
    without it SQLAlchemy persists the member *name* (``SECURITY``) instead of
    its value (``security``). ``validate_strings`` refuses a string outside the
    enum at bind time, where SQLAlchemy's default writes it as is and every later
    read of the row raises ``LookupError``.
    """
    return SqlEnum(
        enum_cls,
        native_enum=False,
        create_constraint=False,
        length=length,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class LenientStrEnum[EnumT: StrEnum](TypeDecorator[EnumT]):
    """A VARCHAR column of a StrEnum whose vocabulary grows from release to
    release: a write must be a member (refused otherwise, as `str_enum` refuses
    it), and a read of a value this release does not know (one a later release
    wrote, read after a rollback) is None instead of a `LookupError` on every
    read of the row."""

    impl = String
    cache_ok = True

    def __init__(self, enum_cls: type[EnumT], length: int) -> None:
        super().__init__(length)
        self.enum_cls = enum_cls

    def process_bind_param(self, value: object, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError(f"{self.enum_cls.__name__} takes a str, not {value!r}")
        return self.enum_cls(value).value

    def process_result_value(self, value: object, dialect: Dialect) -> EnumT | None:
        if not isinstance(value, str):
            return None
        try:
            return self.enum_cls(value)
        except ValueError:
            return None


# luxarch:naming-convention asset v3 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit naming-convention`.
# Canonical fleet SQLAlchemy MetaData naming convention — emitted by `luxarch --emit naming-convention`.
#
# Constraint and index names end up IN THE DATABASE, so every repo must use the SAME convention or
# autogenerate churns and names can't be cleanly ALTER'd across repos. Required by
# `repo.metadata_naming_convention`.
#
# THE KEY DETAIL — use `column_0_N_name` (ALL columns), NOT `column_0_name` / `column_0_label` (the FIRST
# column only). Two multi-column constraints that share a leading column would otherwise generate the SAME
# name and collide the moment DDL runs (asyncpg DuplicateTableError) — silent until create_all/migrate.
# The SQLAlchemy-docs example uses the first-column-only forms; do NOT copy it (in one repo it collided
# and failed 392 tests). `repo.metadata_naming_convention` flags the first-column-only forms for this
# reason.
#
# Note: Postgres truncates identifiers at 63 characters, so `column_0_N_name` on a wide constraint
# truncates — that is expected, not a bug.
#
# Usage:
#
#     from sqlalchemy import MetaData
#     from sqlalchemy.orm import DeclarativeBase
#
#     metadata = MetaData(naming_convention=NAMING_CONVENTION)
#
#     class Base(DeclarativeBase):
#         metadata = metadata
#
# Adopting on a MATURE schema: the next `alembic revision --autogenerate` will propose renaming existing
# constraints to match the convention. Review that migration and apply it deliberately (name-only ALTERs) —
# see `luxarch --playbook alembic`.
#
# Pasted as a block (comments and the dict) below your models module's own docstring.

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    # Common type annotation mapping
    type_annotation_map = {
        datetime: DateTime(timezone=True),
    }


class TimestampMixin:
    """Mixin for adding created_at and updated_at timestamps."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        comment="Timestamp when record was created",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
        comment="Timestamp when record was last updated",
    )


class TableNameMixin:
    """Mixin to automatically generate table name from class name."""

    @declared_attr.directive
    def __tablename__(cls) -> str:
        """Generate table name from class name (convert CamelCase to snake_case)."""
        # Get class name - cls is guaranteed to be a class type in this context
        name: str = cls.__name__  # type: ignore[attr-defined]  # cls is a class in @declared_attr context
        # Convert CamelCase to snake_case
        name = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", name)
        name = re.sub("([a-z0-9])([A-Z])", r"\1_\2", name).lower()
        # Pluralize (simple rule - add 's')
        if not name.endswith("s"):
            name += "s"
        return name


class PrimaryKeyMixin:
    """Mixin for auto-incrementing integer primary key."""

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
        comment="Auto-incrementing primary key",
    )


class UUIDPrimaryKeyMixin:
    """Mixin for UUID primary key."""

    id: Mapped[UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid4,
        comment="UUID primary key",
    )


class SerializerMixin:
    """Mixin for model serialization."""

    def to_dict(
        self,
        exclude: set[str] | None = None,
        include_relationships: bool = False,
    ) -> dict[str, Any]:
        """
        Convert model instance to dictionary.

        Args:
            exclude: Set of field names to exclude
            include_relationships: Whether to include relationship data

        Returns:
            Dictionary representation of the model
        """
        exclude = exclude or set()
        result: dict[str, Any] = {}

        # Get all columns - ensure this is called on a SQLAlchemy model
        if not hasattr(self, "__table__"):
            return result

        for column in self.__table__.columns:
            if column.name not in exclude:
                value = getattr(self, column.name)
                # Convert datetime to ISO format
                if isinstance(value, datetime):
                    value = value.isoformat()
                result[column.name] = value

        # Optionally include relationships
        if include_relationships:
            mapper = inspect(self.__class__)
            if mapper is None:
                return result
            for relationship in mapper.relationships:
                if relationship.key not in exclude:
                    value = getattr(self, relationship.key)
                    if value is not None:
                        if hasattr(value, "__iter__") and not isinstance(value, str):
                            # Collection relationship
                            result[relationship.key] = [
                                (
                                    item.to_dict(
                                        exclude=exclude, include_relationships=False
                                    )
                                    if hasattr(item, "to_dict")
                                    else str(item)
                                )
                                for item in value
                            ]
                        else:
                            # Single relationship
                            result[relationship.key] = (
                                value.to_dict(
                                    exclude=exclude, include_relationships=False
                                )
                                if hasattr(value, "to_dict")
                                else str(value)
                            )

        return result


class BaseModel(Base, PrimaryKeyMixin, TimestampMixin, TableNameMixin, SerializerMixin):
    """
    Base model with common functionality.

    Includes:
    - Auto-incrementing ID
    - created_at and updated_at timestamps
    - Automatic table naming (CamelCase -> snake_case)
    - Serialization methods
    """

    __abstract__ = True


class UUIDBaseModel(
    Base, UUIDPrimaryKeyMixin, TimestampMixin, TableNameMixin, SerializerMixin
):
    """
    Base model with UUID primary key.

    Includes:
    - UUID ID
    - created_at and updated_at timestamps
    - Automatic table naming (CamelCase -> snake_case)
    - Serialization methods
    """

    __abstract__ = True

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        attrs = []
        # The mapped attribute KEYS: iterating `__mapper__.columns` yields Column
        # objects, which getattr() rejects (TypeError on every repr).
        for prop in self.__mapper__.column_attrs:
            key = prop.key
            if key != "id":
                value = getattr(self, key, None)
                if value is not None:
                    # Truncate long strings
                    if isinstance(value, str) and len(value) > 50:
                        value = f"{value[:47]}..."
                    attrs.append(f"{key}={value!r}")
            if len(attrs) >= 3:  # Limit to first 3 attributes
                break

        attrs_str = ", ".join(attrs)
        return f"<{self.__class__.__name__}(id={self.id}, {attrs_str})>"
