"""
Check model - represents health check definitions.
"""

from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.agent_features import listed, needed_features
from app.core.encrypted_types import EncryptedJSON, EncryptedString
from app.core.kept_answer import kept_answer
from app.models.base_model import UUIDBaseModel, str_enum
from app.models.enum_model import (
    ANSWER_CHECK_TYPES,
    FEATURED_CHECK_TYPES,
    AssignmentMode,
    CheckType,
    DnsRecordType,
    HttpMethod,
)

if TYPE_CHECKING:
    from app.models.agent_model import Agent
    from app.models.alert_check_mapping_model import AlertCheckMapping
    from app.models.check_artifact_model import CheckArtifact
    from app.models.check_result_model import CheckResult


class Check(UUIDBaseModel):
    """
    Check model - stores health check definitions.

    Each check is uniquely identified by UUID (id).
    Contains the check configuration (type, target, etc.) and a friendly,
    editable display name.
    """

    __tablename__ = "checks"
    __table_args__ = (
        Index("idx_checks_agent_id", "agent_id"),
        Index("idx_checks_type", "check_type"),
        Index("idx_checks_depends_on_check_id", "depends_on_check_id"),
        Index("idx_checks_script_id", "script_id"),
        # One check of a name on each agent: an import merges by name, and the
        # metrics name a check by its agent and name. A partial index (every
        # row has a name), never a unique constraint: PostgreSQL counts a
        # constraint's columns as a key, so a rename or move would lock the row
        # FOR UPDATE against every report naming the check.
        Index(
            "uq_checks_agent_id_display_name",
            "agent_id",
            "display_name",
            unique=True,
            postgresql_where=text("display_name IS NOT NULL"),
        ),
    )

    # Foreign key to agent (UUID)
    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        comment="Foreign key to agents table (UUID)",
    )

    depends_on_check_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="SET NULL"),
        nullable=True,
        comment="Parent check this one depends on; notifications suppressed when parent is down",
    )

    # Friendly, editable display name
    display_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Friendly display name for the check (editable)",
    )

    check_type: Mapped[CheckType] = mapped_column(
        str_enum(CheckType, 50),
        nullable=False,
        comment="Type of check (ping, http, tcp, json, etc.)",
    )

    # Set the moment the check is made or retyped synthetic, never cleared
    # (`_note_synthetic`): its results may be a script's output whatever its type
    # is now, so a reader not shown scripts reads them as a synthetic run's.
    ran_synthetic: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="Whether the check is or has ever been a synthetic check",
    )

    # Check target (encrypted - may contain credentials in URL)
    target: Mapped[str] = mapped_column(
        EncryptedString(1000),
        nullable=False,
        comment="Target of the check (URL, hostname, IP, etc.) - encrypted at rest",
    )

    # Optional check configuration
    interval_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="How often check runs (in seconds)",
    )

    timeout_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Check timeout (in seconds)",
    )

    description: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
        comment="Human-readable description of the check",
    )

    # Check-type-specific configuration (encrypted - may contain API keys, tokens, etc.)
    check_config: Mapped[dict[str, Any] | None] = mapped_column(
        EncryptedJSON,
        nullable=True,
        comment="Check-type-specific configuration - encrypted at rest (may contain sensitive data)",
    )

    # Retry configuration
    retry_attempts: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default="2",
        comment="Number of retry attempts for a single check execution before marking as failed",
    )

    retry_interval_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=30,
        server_default="30",
        comment="Retry interval in seconds (Heartbeat Retry Interval)",
    )

    resend_notification_after: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Resend notification if down X times consecutively (NULL = disabled)",
    )

    # Latency limits (app.core.latency_limits)
    latency_warn_ms: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Latency past which the check, though up, is degraded (NULL = none)",
    )

    latency_fail_ms: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Latency past which the agent reports a run as failed (NULL = none)",
    )

    # Organization
    tags: Mapped[list[str] | None] = mapped_column(
        ARRAY(String),
        nullable=True,
        comment="Tags for organizing/filtering checks",
    )

    # State tracking
    enabled: Mapped[bool] = mapped_column(
        nullable=False,
        default=True,
        server_default="true",
        comment="Whether check is enabled",
    )

    # Agent assignment strategy (Phase 2)
    assignment_mode: Mapped[AssignmentMode] = mapped_column(
        str_enum(AssignmentMode, 20),
        nullable=False,
        server_default="manual",
        comment="Assignment mode: manual, replicate, distribute",
    )

    agent_selector: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        nullable=True,
        comment="Agent selector for replicate/distribute modes (JSON: {tags: [...]} or {agent_ids: [...]})",
    )

    # Synthetic check script (Playwright Python code)
    script_code: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Python script code for synthetic checks (Playwright async)",
    )

    # The shared script its check_config names (`script_ref`), so that one in use is
    # never deleted and a change of it finds its checks.
    script_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("shared_scripts.id", ondelete="RESTRICT"),
        nullable=True,
        comment="Shared script a synthetic check runs in place of one of its own",
    )

    # Encrypted connection string (for database/MySQL/PostgreSQL checks)
    connection_string_encrypted: Mapped[str | None] = mapped_column(
        EncryptedString(1000),
        nullable=True,
        comment="Encrypted database connection string (automatically encrypted at rest)",
    )

    # Relationships
    agent: Mapped[Agent] = relationship(
        "Agent",
        back_populates="checks",
        foreign_keys=[agent_id],
        lazy="selectin",
    )

    parent_check: Mapped[Check | None] = relationship(
        "Check",
        remote_side="Check.id",
        foreign_keys=[depends_on_check_id],
        back_populates="dependent_checks",
        lazy="selectin",
    )

    # A delete moves a check's dependents to its parent itself; the database clears
    # those left (ON DELETE SET NULL), on each row as it is then: an edit that moved a dependent elsewhere
    # meanwhile is kept, where the ORM would null it from a stale read.
    dependent_checks: Mapped[list[Check]] = relationship(
        "Check",
        back_populates="parent_check",
        foreign_keys=[depends_on_check_id],
        lazy="raise_on_sql",
        passive_deletes=True,
    )

    # What a check has goes with it in the database (ON DELETE CASCADE); without
    # `passive_deletes` a delete reads every result first, and deletes each by itself.
    check_results: Mapped[list[CheckResult]] = relationship(
        "CheckResult",
        back_populates="check",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",  # refuse a lazy load — could be millions of rows
    )

    alert_mappings: Mapped[list[AlertCheckMapping]] = relationship(
        "AlertCheckMapping",
        back_populates="check",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )

    artifacts: Mapped[list[CheckArtifact]] = relationship(
        "CheckArtifact",
        back_populates="check",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )

    def get_config(self, key: str, default: Any = None) -> Any:
        """Get a value from check_config JSONB."""
        return self.check_config.get(key, default) if self.check_config else default

    # Typed reads of check_config. The column is JSON, so a value is only trusted
    # to be the type its accessor promises once it has been checked; anything
    # else reads as None, never as a wrongly-typed value.
    def _config_str(self, key: str) -> str | None:
        value = self.get_config(key)
        return value if isinstance(value, str) else None

    def _config_int(self, key: str) -> int | None:
        value = self.get_config(key)
        # bool is an int subclass; a flag is not a number.
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _config_bool(self, key: str) -> bool | None:
        value = self.get_config(key)
        return value if isinstance(value, bool) else None

    # Uppercased as the request schemas do (`get` is GET); a value outside the
    # set reads as None.
    def _config_http_method(self) -> HttpMethod | None:
        value = (self._config_str("http_method") or "").strip().upper()
        return HttpMethod(value) if value in set(HttpMethod) else None

    def _config_record_type(self) -> DnsRecordType | None:
        value = (self._config_str("record_type") or "").strip().upper()
        return DnsRecordType(value) if value in set(DnsRecordType) else None

    @property
    def fully_qualified_name(self) -> str:
        """Get fully qualified check name (agent_name:display_name)."""
        if hasattr(self, "agent") and self.agent:
            return f"{self.agent.agent_name}:{self.display_name}"
        return f"unknown:{self.display_name}"

    # Convenience properties - declared but NOT as mapped columns
    @property
    def http_method(self) -> HttpMethod | None:
        return self._config_http_method()

    @property
    def verify_ssl(self) -> bool | None:
        return self._config_bool("verify_ssl")

    @property
    def expected_status(self) -> int | None:
        """The one status an answer is judged by; None for a check of a type that gets
        none, whatever a change of type left in its config."""
        if self.check_type not in ANSWER_CHECK_TYPES:
            return None
        return self._config_int("expected_status")

    @property
    def accepted_statuses(self) -> list[str] | None:
        if self.check_type not in ANSWER_CHECK_TYPES:
            return None
        value = self.get_config("accepted_statuses")
        return [str(entry) for entry in value] if isinstance(value, list) else None

    @property
    def assertions(self) -> list[dict[str, Any]] | None:
        """What the check asserts of an answer (`app.shared.check_assertion`). An
        entry of another shape is an empty one, which an agent refuses: the check
        fails, where one left out would pass unjudged."""
        if self.check_type not in ANSWER_CHECK_TYPES:
            return None
        return [
            dict(entry) if isinstance(entry, dict) else {}
            for entry in listed(self.check_config, "assertions")
        ] or None

    @property
    def script_ref(self) -> str | None:
        """The shared script the check runs, by name. `script_id` is the link: a name
        without it was left by a rollback, which wrote the code into the check."""
        value = self._script_setting("script_ref") if self.script_id else None
        return value if isinstance(value, str) else None

    @property
    def script_params(self) -> dict[str, Any] | None:
        """What its script is given as `params`."""
        value = self._script_setting("script_params")
        return value if isinstance(value, dict) else None

    @property
    def script_secrets(self) -> list[str] | None:
        """The stored secrets its script is given, by name."""
        value = self._script_setting("script_secrets")
        return [str(name) for name in value] if isinstance(value, list) else None

    def _script_setting(self, key: str) -> Any:
        """A setting of a synthetic check's script; None for any other type."""
        return self.get_config(key) if self.check_type == CheckType.SYNTHETIC else None

    @property
    def headers(self) -> dict[str, str] | None:
        """What the check sends of its own; None for a type that sends none."""
        value = self._request_setting("headers")
        if not isinstance(value, dict):
            return None
        return {str(name): str(text) for name, text in value.items()} or None

    @property
    def body(self) -> str | None:
        value = self._request_setting("body")
        return value if isinstance(value, str) else None

    @property
    def connect_to(self) -> str | None:
        """The address dialled in place of the target's name."""
        value = self._request_setting("connect_to")
        return value if isinstance(value, str) else None

    def _request_setting(self, key: str) -> Any:
        """A setting of an http or json check's request; None for any other type."""
        return self.get_config(key) if self.check_type in ANSWER_CHECK_TYPES else None

    @property
    def keep_failed_answer(self) -> bool | None:
        """Whether a failed run keeps the start of its answer; None for a check of a
        type that gets none."""
        if self.check_type not in ANSWER_CHECK_TYPES:
            return None
        return self._config_bool("keep_failed_answer") is True

    @property
    def tls(self) -> bool | None:
        """Whether a tcp check finishes a TLS handshake; None for any other type."""
        if self.check_type != CheckType.TCP:
            return None
        return self._config_bool("tls") is True

    def kept_answer(self, success: bool, answer: str | None) -> str | None:
        """What of an `answer` an agent sent with a result is stored: the start of a
        failed one, for a check set to keep it. An agent that has not yet heard that it
        was switched off still sends it."""
        return kept_answer(success, answer, keeps=self.keep_failed_answer)

    @property
    def needed_features(self) -> frozenset[str]:
        """What an agent needs to run this check."""
        featured = self.check_type in FEATURED_CHECK_TYPES
        return needed_features(
            self.check_type,
            self.check_config if featured else None,
            self.latency_fail_ms,
        )

    @property
    def json_path(self) -> str | None:
        return self._config_str("json_path")

    @property
    def expected_value(self) -> str | None:
        return self._config_str("expected_value")

    @property
    def record_type(self) -> DnsRecordType | None:
        return self._config_record_type()

    @property
    def nameserver(self) -> str | None:
        return self._config_str("nameserver")

    @property
    def port(self) -> int | None:
        return self._config_int("port")

    @property
    def expect_value(self) -> str | None:
        return self._config_str("expect_value")

    @property
    def connection_string(self) -> str | None:
        """The database connection string, decrypted.

        Kept in `check_config` (encrypted at rest), where create and update
        write it and the agent reads it; a value only in
        `connection_string_encrypted` is still read. Only a database check has
        one: a value left in the config of a check whose type changed is not.
        """
        if self.check_type not in (CheckType.MYSQL, CheckType.POSTGRES):
            return None
        return self._config_str("connection_string") or self.connection_string_encrypted

    @connection_string.setter
    def connection_string(self, value: str | None) -> None:
        """Set the connection string in `check_config` (encrypted at rest)."""
        config = dict(self.check_config or {})
        if value is None:
            config.pop("connection_string", None)
        else:
            config["connection_string"] = value
        self.check_config = config

    @property
    def query(self) -> str | None:
        return self._config_str("query")

    @validates("check_type")
    def _note_synthetic(self, _key: str, check_type: CheckType) -> CheckType:
        """Mark the check `ran_synthetic` when it is given the synthetic type, by
        any path that sets it (create, update, clone, import)."""
        if check_type == CheckType.SYNTHETIC:
            self.ran_synthetic = True
        return check_type

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return (
            f"<Check(id={self.id}, name={self.display_name!r}, "
            f"type={self.check_type!r}, target={self.target!r})>"
        )
