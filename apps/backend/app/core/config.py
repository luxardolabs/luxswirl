"""
Application configuration using Pydantic Settings.

This replaces the old config.py with a more structured approach.
"""

import json
import ssl
from functools import lru_cache
from typing import Annotated, Literal, NamedTuple, Self
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import (
    AliasChoices,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import make_url
from sqlalchemy.exc import ArgumentError

from app.core.database_tls import verifying_context
from app.core.default_settings import MAX_RETENTION_DAYS, MIN_RETENTION_DAYS
from app.core.rate_limit_format import check_rate_limit
from app.core.trusted_host import AllowedHosts
from app.shared.logger import given_log_level, log_level


class MigrationAddresses(NamedTuple):
    """The addresses `alembic upgrade` works at."""

    superuser: str
    # The server's own role, "" where it has none.
    app: str


class DatabaseSettings(BaseSettings):
    """Database configuration settings."""

    url: str = Field(
        default="postgresql+asyncpg://luxswirl:luxswirl@localhost:5432/luxswirl",
        description="Database connection URL",
    )
    app_url: str = Field(
        default="",
        description="The address the server signs in at, where DATABASE__URL is the "
        "database's superuser: `alembic upgrade` makes its role. compose.yml "
        "gives the server this one as its DATABASE__URL",
    )
    superuser_url: str = Field(
        default="",
        description="The superuser's address, for `alembic upgrade` in the server's own "
        "container, whose DATABASE__URL is the server's. setup.sh gives it for that run",
    )
    tls: bool = Field(
        default=False,
        description="Encrypt every connection to the database and verify its "
        "certificate; a server that offers no TLS is refused before the login is sent",
    )
    tls_ca_file: str = Field(
        default="",
        description="The authorities that sign the database's certificate, a PEM file "
        "in the server's container. Empty: the ones public certificates are signed by",
    )
    echo: bool = Field(default=False, description="Echo SQL statements")
    pool_size: int = Field(default=20, ge=1, le=100, description="Connection pool size")
    max_overflow: int = Field(
        default=10, ge=0, le=50, description="Max overflow connections"
    )
    pool_pre_ping: bool = Field(
        default=True, description="Verify connections before use"
    )
    postgres_major: int | None = Field(
        default=None,
        description="The PostgreSQL compose.yml's own database runs on, which it sets: "
        "migrations refuse that database on another. Unset, any is taken",
    )

    @property
    def expected_postgres_major(self) -> int | None:
        """`postgres_major` where the database is compose.yml's own service. None for one
        of the operator's, which is on whatever PostgreSQL they chose."""
        ours = self.is_own(self.migrates_as.superuser)
        return self.postgres_major if ours else None

    @staticmethod
    def is_own(url: str) -> bool:
        """Whether the database is compose.yml's own service, and no operator's."""
        return make_url(url).host == "timescaledb"

    @property
    def migrates_as(self) -> MigrationAddresses:
        """Who prepares the database, and who migrates it.

        In the server's own container DATABASE__URL is where the server signs in, whatever
        gave it: one that is neither of the two addresses of the env file is of an
        override's (compose.override.yml), and that database is the one to migrate.
        """
        if not self.superuser_url:
            return MigrationAddresses(self.url, self.app_url)
        if self.url != (self.app_url or self.superuser_url):
            return MigrationAddresses(self.url, "")
        return MigrationAddresses(self.superuser_url, self.app_url)

    @field_validator("url", "app_url", "superuser_url")
    @classmethod
    def validate_url(cls, v: str, info: ValidationInfo) -> str:
        """Refuse an address that does not parse, or whose password holds an
        unescaped `@` and so reads as part of the host: a connection would fail
        quoting it. The refusal is raised at import, before the log redactor runs,
        so it quotes nothing of the address."""
        if not v and info.field_name != "url":
            return v
        try:
            address = make_url(v)
        except ArgumentError, ValueError:
            readable = False
        else:
            # `p@ss` puts `ss@db` in the host, and `p@s/s` puts `s@db:5432/name`
            # in the database's name.
            database = address.database or ""
            readable = "@" not in (address.host or "") and not (
                "@" in database and "/" in database
            )
        if not readable:
            raise ValueError(
                f"DATABASE__{str(info.field_name).upper()} is not a database address "
                "(postgresql+asyncpg://user:password@host:5432/name). A password's "
                "special characters are percent-encoded: @ is %40, : is %3A, / is %2F"
            )
        return v

    @property
    def tls_context(self) -> ssl.SSLContext | None:
        """What each connection is verified by, None where `tls` is off."""
        return verifying_context(self.tls_ca_file) if self.tls else None

    @model_validator(mode="after")
    def validate_tls(self) -> Self:
        """Refuse an authority's file that would go unused, or cannot be."""
        if self.tls_ca_file and not self.tls:
            raise ValueError(
                "DATABASE__TLS_CA_FILE is set and DATABASE__TLS is not, so nothing would "
                "be verified by it. Set DATABASE__TLS=true, or take the file out"
            )
        try:
            _ = self.tls_context
        except OSError as error:
            raise ValueError(
                "DATABASE__TLS_CA_FILE is no file of certificates (PEM) that the server "
                f"can read: {error.strerror or error}"
            ) from None
        return self

    model_config = SettingsConfigDict(
        env_prefix="DATABASE_",
        extra="ignore",  # Ignore extra fields
        hide_input_in_errors=True,  # The address carries the password
    )


class ServerSettings(BaseSettings):
    """LuxSwirl server configuration."""

    host: str = Field(default="0.0.0.0", description="Host to bind to")
    port: int = Field(default=9000, ge=1, le=65535, description="Port to listen on")
    environment: Literal["development", "staging", "production"] = Field(
        default="development",
        description="Environment",
    )
    workers: int = Field(
        default=1, ge=1, le=16, description="Number of worker processes"
    )
    reload: bool = Field(
        default=False, description="Enable auto-reload for development"
    )

    # CORS settings
    # CRITICAL: Set this to your public-facing URL that users access in their browser
    # Example: If users access https://luxswirl.example.com:9000/, set to:
    #   SERVER__CORS_ORIGINS='["https://luxswirl.example.com:9000"]'
    # MUST be configured - no safe default exists
    cors_origins: list[str] = Field(
        default=[],  # Empty - MUST be set via environment or compose file
        description=(
            "Allowed CORS origins - MUST match the exact URL users access in browser. "
            "This is your nginx public domain (e.g., https://luxswirl.example.com:9000)"
        ),
    )
    cors_credentials: bool = Field(
        default=True,
        description="Allow credentials (cookies/auth headers) in CORS requests",
    )
    cors_methods: list[str] = Field(default=["*"], description="Allowed HTTP methods")
    cors_headers: list[str] = Field(default=["*"], description="Allowed headers")

    # Query time windows
    agent_active_window_minutes: int = Field(
        default=10,
        ge=1,
        le=1440,
        description="Consider agent active if seen within this many minutes",
    )
    latest_results_window_minutes: int = Field(
        default=5,
        ge=1,
        le=60,
        description="Show latest results from last N minutes",
    )
    metrics_ttl_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="Metrics stale after N seconds",
    )

    # Retention
    default_retention_days: int = Field(
        default=90,
        ge=1,
        le=MAX_RETENTION_DAYS,
        description=(
            "Days a new install keeps check results: what the TimescaleDB policy and "
            "the database.retention_days setting start at, and what a reset returns to"
        ),
    )

    # Agent communication intervals (global defaults)
    default_heartbeat_interval: int = Field(
        default=5,
        ge=1,
        le=600,
        description="Default heartbeat interval in seconds",
    )
    default_check_sync_interval: int = Field(
        default=60,
        ge=10,
        le=600,
        description="Default check sync interval in seconds",
    )

    # Job system settings
    job_retention_days: int = Field(
        default=7,
        ge=1,
        le=365,
        description="How long to keep completed jobs before auto-purge (days)",
    )
    job_purge_interval_hours: int = Field(
        default=1,
        ge=1,
        le=24,
        description="How often to run job cleanup task (hours)",
    )
    job_max_dispatch_per_heartbeat: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum jobs to dispatch per heartbeat",
    )

    # Database maintenance settings
    database_maintenance_interval_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description="How often the Database Maintenance job runs (VACUUM, aggregate refresh), in hours",
    )

    model_config = SettingsConfigDict(
        env_prefix="SERVER_",
        extra="ignore",  # Ignore extra fields
    )

    @property
    def first_retention_days(self) -> int:
        """The days a new install keeps check results: `default_retention_days`, or
        the fewest the setting takes when it asks for fewer."""
        return max(self.default_retention_days, MIN_RETENTION_DAYS)

    @property
    def cors_origin_hosts(self) -> list[str]:
        """The hostnames of the configured CORS origins (`*` and malformed entries name none)."""
        hosts = (urlsplit(origin.strip()).hostname for origin in self.cors_origins)
        return [host for host in hosts if host]


class SecuritySettings(BaseSettings):
    """Security configuration."""

    auth_enabled: bool = Field(default=True, description="Enable authentication")
    # Rate Limiting
    login_rate_limit: str = Field(
        default="10/15minutes",
        description=(
            "Default of the security.login_rate_limit setting: password checks "
            "per IP at /login and the change-password form (count/period)"
        ),
    )
    api_rate_limit: str = Field(
        default="100/minute",
        description=(
            "Default of the security.api_rate_limit setting: requests per IP "
            "to /metrics (count/period)"
        ),
    )
    agent_api_rate_limit: str = Field(
        default="600/minute",
        description=(
            "Rate limit per IP on the agent-authenticated routes (heartbeat, "
            "reports, check list, job start and results, artifacts) and on key "
            "recovery, one budget "
            "per key-checking dependency. Each request bcrypt-checks the "
            "agent's key, so this bounds key guessing; it sits well above real "
            "agent traffic (a report every 10 s, plus polling) so many agents "
            "behind one NAT address are not throttled"
        ),
    )
    admin_api_rate_limit: str = Field(
        default="300/minute",
        description=(
            "Rate limit per API token on the admin API (/api/v1/admin). Keyed "
            "on the token, not the address, so scripts behind one address do "
            "not share a bucket"
        ),
    )
    registration_rate_limit: str = Field(
        default="5/hour",
        description=(
            "Default of the security.registration_rate_limit setting: agent "
            "registrations per IP, refused keys included, and refused key "
            "recoveries per IP (count/period)"
        ),
    )
    status_page_rate_limit: str = Field(
        default="120/minute",
        description=(
            "Rate limit per IP on each public status page route (/status/{slug} "
            "and its /partial refresh, one budget each). Anyone may ask for a "
            "public page, and each request reads every check on it, so this "
            "bounds what one address can make the database do; an open page "
            "polls three times a minute, so the default lets about forty "
            "viewers share one address"
        ),
    )
    password_reset_rate_limit: str = Field(
        default="20/hour",
        description=(
            "Rate limit for admin password resets per IP. Looser than "
            "login_rate_limit because the caller is already an authenticated "
            "admin and may legitimately reset several accounts in a row — but "
            "not unlimited, because the route still carries a credential."
        ),
    )

    # Trusted proxies for X-Forwarded-For handling. When the direct TCP peer is
    # one of them, the rightmost untrusted X-Forwarded-For hop is used as the
    # client IP for rate limiting and audit logs. Any other peer's header is
    # ignored, so it cannot pick its own rate-limit bucket. The default trusts a
    # proxy on the same host (loopback) and the shipped compose proxy by its
    # service name, never a whole private range: a client on a private network
    # beside the server is a client, not a proxy.
    trusted_proxy_networks: list[str] = Field(
        default=["127.0.0.0/8", "::1/128"],
        description=(
            "CIDR ranges of trusted reverse proxies. X-Forwarded-For is honored only "
            "when the direct TCP peer is within one of these networks (or is a "
            "trusted_proxy_hosts address)."
        ),
    )
    trusted_proxy_hosts: list[str] = Field(
        default=["nginx"],
        description=(
            "Host names of trusted reverse proxies, resolved in the background and "
            "re-resolved every 30 seconds; X-Forwarded-For is honored from the "
            "addresses they resolve to. The default is the shipped compose proxy's "
            "service name; a name that does not resolve trusts nothing."
        ),
    )

    # Session Cookie Configuration
    session_cookie_name: str = Field(
        default="luxswirl_session",
        description="Name of session cookie (must be unique if multiple apps on same subdomain)",
    )
    # httponly / secure / samesite are deliberately NOT settings. They are written as
    # literals at every set_cookie site (fw.secure_cookies): a dial lets a deployment
    # silently downgrade every session cookie, and an indirection hides a call site that
    # disagrees with the rest. Dev runs like prod. See `luxarch --playbook cookie-security`.
    session_cookie_path: str = Field(
        default="/",
        description="Path for session cookie",
    )

    # Field-level encryption for sensitive database data. Required, no default:
    # the deployment sets SECURITY__FIELD_ENCRYPTION_KEY to a Fernet key. An
    # unset, empty or malformed value refuses to start.
    field_encryption_key: str = Field(
        min_length=32,
        description=(
            "Fernet key for encrypting sensitive database fields (check targets, "
            "check_config, connection strings): SECURITY__FIELD_ENCRYPTION_KEY"
        ),
    )

    @field_validator(
        "login_rate_limit",
        "api_rate_limit",
        "agent_api_rate_limit",
        "admin_api_rate_limit",
        "registration_rate_limit",
        "status_page_rate_limit",
        "password_reset_rate_limit",
    )
    @classmethod
    def validate_rate_limit(cls, v: str) -> str:
        """Refuse a limit slowapi could not count with, so the server will not
        start on one rather than fail every request to its route."""
        return check_rate_limit(v)

    @field_validator("field_encryption_key")
    @classmethod
    def validate_encryption_key(cls, v: str) -> str:
        """Refuse a value that is not a Fernet key (url-safe base64 of 32 bytes)."""
        try:
            Fernet(v.encode())  # raises if invalid format/length
        except Exception as e:
            raise ValueError(
                "SECURITY__FIELD_ENCRYPTION_KEY is not a Fernet key "
                "(url-safe base64 of 32 bytes)"
            ) from e

        return v

    # Unknown keys are ignored, like the other settings groups: an env file that still
    # sets a retired key (SECURITY__INITIAL_ADMIN_*, replaced by INITIAL_ADMIN_*) must
    # not stop the server. main.py logs a warning naming any retired key it finds.
    # A refused value never appears in the error: it is raised at import, before
    # the log redactor runs, and the value may be a real secret mistyped.
    model_config = SettingsConfigDict(
        env_prefix="SECURITY_", extra="ignore", hide_input_in_errors=True
    )


def _default_module_levels() -> dict[str, str]:
    return {
        "luxswirl.services.check": "ERROR",
        "luxswirl.services.check_result": "ERROR",
    }


class LoggingSettings(BaseSettings):
    """Logging configuration. No value of a level stops the server: one that cannot be
    read is as if not given. Of the level's two names, `LOG__` is read first, and one that is
    empty, or no level, is passed over."""

    level: str = Field(
        default="INFO",
        validation_alias=AliasChoices("LOG__LEVEL", "LOG_LEVEL"),
        description="Log level",
    )
    format: str = Field(
        default="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        description="Log format",
    )
    enable_file_log: bool = Field(default=True, description="Enable file logging")
    log_dir: str = Field(default="logs", description="Log directory")
    max_bytes: int = Field(default=10485760, description="Max log file size (10MB)")
    backup_count: int = Field(default=5, description="Number of backup log files")

    # Levels by logger, as a JSON object: {"luxswirl.services.check": "WARNING"}, in place
    # of the defaults. LOG_MODULE_LEVELS is not read here: the logging module applies it
    # over these.
    module_levels: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=_default_module_levels,
        validation_alias="LOG__MODULE_LEVELS",
        description="Module-specific log levels",
    )

    @field_validator("level", mode="before")
    @classmethod
    def read_level(cls, value: object) -> str:
        """The level given, else the first of the two names that can be read."""
        return log_level(value) or given_log_level()

    @field_validator("module_levels", mode="before")
    @classmethod
    def read_module_levels(cls, value: object) -> dict[str, str]:
        """The levels given, less any that is none; the default when they are no JSON
        object."""
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError, RecursionError:
                value = None
        if not isinstance(value, dict):
            return _default_module_levels()
        levels = {str(name): log_level(level) for name, level in value.items()}
        return {name: level for name, level in levels.items() if level is not None}

    # No `populate_by_name`: it would read `module_levels` from LOG_MODULE_LEVELS too.
    model_config = SettingsConfigDict(env_prefix="LOG_", env_ignore_empty=True)


class Settings(BaseSettings):
    """Main application settings."""

    app_name: str = Field(default="LuxSwirl", description="Application name")
    app_version: str = Field(default="dev", description="Application version")
    build_timestamp: str = Field(
        default="unknown", description="Build timestamp (ISO 8601)"
    )
    build_commit: str = Field(
        default="local", description="Commit the running image was built from"
    )
    debug: bool = Field(default=False, description="Debug mode")

    # The Host names this deployment serves (ALLOWED_HOSTS in .env.<env>, comma-separated).
    # Required, no default: an unset, empty or `*` value refuses to start. It must list the
    # public hostname nginx forwards AND the in-network name the agent posts to
    # (luxswirl_server, plus any STACK_SUFFIX).
    allowed_hosts: AllowedHosts

    # Sub-settings
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    server: ServerSettings = Field(default_factory=ServerSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)

    # API versioning
    api_v1_prefix: str = Field(default="/api/v1", description="API v1 prefix")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    @property
    def same_origin_hosts(self) -> list[str]:
        """The hosts a browser request may come from: ALLOWED_HOSTS plus the CORS origins'."""
        return [*self.allowed_hosts, *self.server.cors_origin_hosts]


@lru_cache
def get_settings() -> Settings:
    """
    Get cached settings instance.

    Returns:
        Settings instance
    """
    return Settings()


# Convenience accessor
settings = get_settings()
