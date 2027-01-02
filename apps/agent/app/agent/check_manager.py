"""
Agent check configuration management.

Handles loading, caching, and managing check configurations including:
- Fetching checks from server API
- Offline caching for resilience (with encryption)
- Check type registration
- Configuration transformation (server format -> agent format)

Security: Checks cache is encrypted using Fernet to protect database passwords
and other sensitive configuration data stored in check definitions. Its key is
the install's own, kept in the data directory (`install_key.py`), not on the
reports volume the cache sits on.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken

from app.agent import server_api
from app.agent.admission import Admission
from app.agent.credentials import AgentCredentials
from app.agent.features import agent_features
from app.agent.http_client import names_agent_unknown, server_client, server_refused
from app.agent.install_key import legacy_key
from app.checks._secrets import GivenSecrets
from app.checks._ssrf_policy import apply_server_policy, block_private_networks
from app.checks.base import BaseCheck, CheckConfigError
from app.checks.unloadable import UnloadableCheck
from app.core.telemetry import create_client_span
from app.shared.agent_protocol import response_data
from app.shared.check_error import CheckFailureKind
from app.shared.log_redaction import hide_in_logs
from app.shared.logger import get_logger
from app.shared.tcp_target import split_stored

logger = get_logger("luxswirl.agent.check_manager")


# Seconds between a check's runs when neither it nor the agent's config says.
_DEFAULT_INTERVAL = 60


def _tcp_endpoint(target: str) -> tuple[str, int]:
    """The host and port a TCP check's stored `target` names.

    Raises:
        CheckConfigError: It names no usable port. The message quotes nothing of
            the target.
    """
    try:
        host, port = split_stored(target)
    except ValueError as e:
        raise CheckConfigError(f"Invalid TCP target: {e}") from None
    if port is None:
        raise CheckConfigError(
            "The TCP target has no port: edit the check and write it as host:port"
        )
    return host, port


class AgentKeptOut(Exception):
    """The server's own word against this agent on a checks fetch: a 401 or
    403 it marked, or its marked agent-unknown 404 (`server_refused`)."""


class CheckManager:
    """Manages check configurations and registration."""

    # Salt of the key the cache was once encrypted under (derived from hostname
    # + machine-id): kept only to read a cache written under it.
    LEGACY_ENCRYPTION_SALT = b"luxswirl-checks-cache-v1"

    def __init__(
        self,
        config: dict[str, Any],
        cache_file: Path,
        credentials: AgentCredentials,
        # Callback for re-registration when agent becomes orphaned
        on_orphaned_agent: Callable[[], Awaitable[bool]] | None,
        admission: Admission | None = None,
    ) -> None:
        """
        Initialize check manager.

        Args:
            config: Agent configuration
            cache_file: Path to checks cache file
            credentials: AgentCredentials instance
            on_orphaned_agent: Callback for re-registration when agent is orphaned
            admission: The gate the server's answers to a checks fetch move
        """
        self.config = config
        self.cache_file = cache_file
        self.credentials = credentials
        self.on_orphaned_agent = on_orphaned_agent
        self.admission = admission if admission is not None else Admission()
        # Whether the last load_checks got its checks from the server.
        self.served = False
        # The version the server gave the list it last served; None when it gave none
        # (a server from before the list said one).
        self.served_version: str | None = None
        # The checks the server last served, kept so a failed fetch leaves them
        # running where the cache could not be written.
        self._last_served: list[dict[str, Any]] | None = None
        self.logger = logger

        # Check type registry
        self.check_registry: dict[str, type[BaseCheck]] = {}

        # Check stats tracking
        self.check_stats: dict[str, dict[str, Any]] = {}

        # Config version tracking
        self.config_version: str | None = None

    def register_check_type(self, name: str, check_class: type[BaseCheck]) -> None:
        """
        Register a check type with the agent.

        Args:
            name: The name of the check type
            check_class: The class implementing the check
        """
        self.check_registry[name] = check_class
        self.logger.info(
            "Registered check type",
            extra={"check_type": name},
        )

    def save_checks_cache(
        self, checks: list[dict[str, Any]], version: str | None = None
    ) -> None:
        """
        Save checks to encrypted cache file for offline capability.

        Checks contain sensitive data (database passwords, API keys) so they
        are encrypted using Fernet before writing to disk.

        Args:
            checks: List of check configurations
            version: Config version to cache
        """
        try:
            agent_id = self.config.get("agent_id", "unknown")
            cache_data = {
                "checks": checks,
                "config_version": version or self.config_version,
                "cached_at": datetime.now(UTC).isoformat(),
                "agent_id": str(agent_id) if agent_id != "unknown" else "unknown",
                "check_count": len(checks),
                # An agent restarted while the server is down keeps its policy.
                "block_private_networks": block_private_networks(),
            }

            # Encrypt the cache data
            fernet = Fernet(self.credentials.encryption_key())
            plaintext = json.dumps(cache_data).encode()
            encrypted = fernet.encrypt(plaintext)

            # Write encrypted binary data
            self.cache_file.write_bytes(encrypted)

            # Set restrictive permissions
            try:
                self.cache_file.chmod(0o600)
            # swallowed-exceptions: the check loop must outlive one bad check — a raise here stops every other check on this agent
            except Exception:
                self.logger.warning(
                    "Failed to set 0600 permissions on cache file",
                    exc_info=True,
                )

            self.logger.debug(
                "Saved checks to encrypted cache",
                extra={
                    "check_count": len(checks),
                    "cache_file": str(self.cache_file),
                    "version": version,
                },
            )
        # swallowed-exceptions: the check loop must outlive one bad check — a raise here stops every other check on this agent
        except Exception:
            self.logger.warning("Failed to save checks cache", exc_info=True)

    def _decrypt_cache(self, content: bytes) -> tuple[bytes, bool] | None:
        """The cache's plaintext, and whether it was under the old derived key
        (and so is to be written again under the install's); None when neither
        key opens it.
        """
        try:
            return Fernet(self.credentials.encryption_key()).decrypt(content), False
        except InvalidToken:
            self.logger.info(
                "Checks cache is not under the install's key: trying the legacy key",
                extra={"cache_file": str(self.cache_file)},
            )
        try:
            plaintext = Fernet(legacy_key(self.LEGACY_ENCRYPTION_SALT)).decrypt(content)
        except InvalidToken:
            self.logger.warning(
                "Checks cache cannot be decrypted with the install's key; "
                "it will be refreshed from the server",
                extra={"cache_file": str(self.cache_file)},
            )
            return None
        return plaintext, True

    def drop_checks_cache(self) -> None:
        """Delete the check cache, so no restart runs the checks it held.

        A cache the agent cannot delete (its data directory turned read-only)
        is logged as an error: the checks already stop in memory, and the
        next drop tries the file again.
        """
        self._last_served = None
        self.config_version = None
        try:
            self.cache_file.unlink(missing_ok=True)
        except OSError:
            self.logger.exception(
                "Cannot delete the checks cache: a restart would run its checks",
                extra={"cache_file": str(self.cache_file)},
            )

    def load_checks_cache(self) -> tuple[list[dict[str, Any]], str | None]:
        """
        Load checks from encrypted cache file (with auto-migration from plaintext).

        Returns:
            Tuple of (checks, config_version)
        """
        try:
            if not self.cache_file.exists():
                return [], None

            # Read file content as binary to support both formats
            content = self.cache_file.read_bytes()

            # Try plaintext JSON first (legacy format)
            try:
                cache_data = json.loads(content.decode())
                self.logger.info("Loaded plaintext checks cache (legacy format)")

                # Auto-migrate to encrypted format
                checks = cache_data.get("checks", [])
                version = cache_data.get("config_version")
                if checks:
                    self.logger.info("Migrating checks cache to encrypted format...")
                    self.save_checks_cache(checks, version)
                    self.logger.info(
                        "✅ Migration complete - checks cache now encrypted"
                    )

            except json.JSONDecodeError, UnicodeDecodeError:
                # Not JSON - must be encrypted format
                opened = self._decrypt_cache(content)
                if opened is None:
                    return [], None
                decrypted, under_legacy_key = opened
                cache_data = json.loads(decrypted.decode())
                self.logger.debug("Loaded encrypted checks cache")
                if under_legacy_key:
                    self.logger.info(
                        "Re-encrypting checks cache under the install's key"
                    )
                    self.save_checks_cache(
                        cache_data.get("checks", []), cache_data.get("config_version")
                    )

            checks = cache_data.get("checks", [])
            version = cache_data.get("config_version")
            cached_at = cache_data.get("cached_at")
            apply_server_policy(cache_data)

            self.logger.info(
                "Loaded checks from cache",
                extra={
                    "check_count": len(checks),
                    "cached_at": cached_at,
                    "version": version,
                },
            )
            return checks, version

        # swallowed-exceptions: the check loop must outlive one bad check — a raise here stops every other check on this agent
        except Exception:
            self.logger.warning("Failed to load checks cache", exc_info=True)
            return [], None

    async def fetch_checks_from_server(self) -> list[dict[str, Any]]:
        """
        Fetch checks from the server API.

        Returns:
            List of check configurations from the server
        """
        agent_id = self.config.get("agent_id")
        if not agent_id:
            self.logger.warning("No agent_id configured, cannot fetch checks")
            return []

        auth_key = self.config.get("auth_key")
        api_url = server_api.checks_url(self.config)

        headers = {}
        if auth_key:
            headers["Authorization"] = f"Bearer {auth_key}"

        try:
            client = server_client()
            with create_client_span("CheckManager", "get_checks"):
                response = await client.get(
                    api_url,
                    params={
                        "agent_id": str(agent_id),
                        "features": agent_features(self.config),
                    },
                    headers=headers,
                    timeout=10.0,
                )
            response.raise_for_status()
            data = response_data(response.json())

            checks: list[dict[str, Any]] = data.get("checks", [])
            version = data.get("config_version")
            self.served_version = version if isinstance(version, str) else None
            # Before any check runs: the first heartbeat may come later.
            apply_server_policy(data)
            self.logger.info(
                "Fetched checks from server",
                extra={"check_count": len(checks)},
            )
            return checks

        except httpx.HTTPStatusError as e:
            if names_agent_unknown(e.response):
                # The server's own word that it has no such agent (deleted,
                # or its database reset). Any other 404 (a proxy's, a wrong
                # route's) is temporary: the agent runs from its cache and
                # keeps its credentials.
                self.logger.warning(
                    "The server has no such agent (deleted, or its database reset)",
                    extra={"agent_id": str(agent_id)},
                )
                # Re-registration runs at most once per backoff interval, and
                # replaces the credentials only once the server has taken it;
                # past that, the agent stays held out and runs nothing.
                if self.on_orphaned_agent and await self.on_orphaned_agent():
                    self.logger.info(
                        "Re-registration successful",
                        extra={"agent_id": str(self.config.get("agent_id"))},
                    )
                    # Retry fetching checks with new credentials
                    return await self.fetch_checks_from_server()
                self.logger.warning("Re-registration not done: running no checks")
                raise AgentKeptOut("The server has no such agent") from e
            if server_refused(e.response):
                self.logger.warning(
                    "The server refuses this agent's checks fetch",
                    extra={
                        "agent_id": str(agent_id),
                        "status_code": e.response.status_code,
                    },
                )
                raise AgentKeptOut("The server refuses this agent") from e
            self.logger.exception(
                "Failed to fetch checks from server",
                extra={"status_code": e.response.status_code},
            )
            raise
        except Exception:
            self.logger.exception("Failed to fetch checks from server")
            raise

    async def load_checks(self) -> list[BaseCheck]:
        """
        Load checks from server API (or fallback to cache/local config).

        Checks the server serves admit the agent (`Admission`). A temporary
        failure (the server unreachable, an unmarked 4xx or 5xx) runs the
        checks it last served, else the cached ones, unless the server holds the
        agent out. The server's own refusal (`AgentKeptOut`) holds it out: the
        cache is deleted and none load.

        Returns:
            List of instantiated check objects
        """
        checks: list[BaseCheck] = []
        check_configs = []

        # Try to fetch from server first
        self.served = False
        try:
            server_checks = await self.fetch_checks_from_server()
            check_configs = server_checks
            self._last_served = server_checks
            # The server serves checks only to an agent it admits.
            self.admission.admit()
            self.served = True
            self.logger.info(
                "Loaded checks from server",
                extra={"check_count": len(check_configs)},
            )
            # Save to cache for offline capability
            self.save_checks_cache(
                check_configs, self.served_version or self.config_version
            )
        except AgentKeptOut:
            # The server's own word: nothing runs, now or after a restart,
            # until it admits this agent again.
            self.admission.hold("the server refused its checks fetch")
            self._last_served = None
            check_configs = []
        except Exception:
            # The server could not be reached, or answered with an error it
            # did not mark: run the cache, unless the server holds this agent
            # out.
            self.logger.warning("Could not fetch from server", exc_info=True)
            cached_checks: list[dict[str, Any]] = []
            cached_version: str | None = None
            kept = None if self.admission.held else self._last_served
            if kept is None and not self.admission.held:
                cached_checks, cached_version = self.load_checks_cache()

            if kept is not None:
                check_configs = kept
                self.logger.info(
                    "Keeping the checks the server last served",
                    extra={"check_count": len(kept)},
                )
            elif cached_checks:
                check_configs = cached_checks
                # Restore the cached version so we stay in sync
                self.config_version = cached_version
                self.logger.info(
                    "Using cached checks",
                    extra={"cached_version": cached_version},
                )
            else:
                # No fallback to local config - server is source of truth
                self.logger.warning(
                    "No cache available and server unreachable - no checks to load"
                )
                check_configs = []

        for check_cfg in check_configs:
            check = self._load_check(check_cfg)
            if check is None:
                continue
            checks.append(check)
            self.check_stats[check.name] = {
                "total_runs": 0,
                "successes": 0,
                "failures": 0,
                "total_latency": 0,
            }

        return checks

    def build(self, check_cfg: dict[str, Any]) -> BaseCheck | None:
        """The check `check_cfg` describes, for a run someone asked for: it joins
        neither the checks that run on their interval nor the cache."""
        return self._load_check(check_cfg)

    def _load_check(self, check_cfg: dict[str, Any]) -> BaseCheck | None:
        """The check `check_cfg` describes, or None when it is not to run: a
        disabled check, or an older server's self-monitoring one.

        One that cannot be built is an `UnloadableCheck`, whose results say why,
        so it is seen as failing and no other check is affected. Only an entry
        with no id or no type, which no result could name, is left out.
        """
        check_name = check_cfg.get("display_name", "unknown")
        if not check_cfg.get("id") or not check_cfg.get("check_type"):
            self.logger.warning(
                "Check has no id or no check_type: not loaded",
                extra={"check_name": check_name},
            )
            return None
        check_type = str(check_cfg["check_type"])
        if check_type == "internal":
            return None
        if not check_cfg.get("enabled", True):
            self.logger.debug(
                "Skipping disabled check",
                extra={"check_name": check_name},
            )
            return None
        try:
            check_class = self.check_registry.get(check_type)
            if check_class is None:
                raise CheckConfigError(
                    f"This agent does not run {check_type} checks: update the agent"
                )
            check = check_class(
                self._transform_check_config(check_cfg, check_type, check_name)
            )
        except CheckConfigError as e:
            self.logger.warning(
                "Check cannot be loaded: it reports a failed result",
                extra={"check_name": check_name, "error_type": type(e).__name__},
                exc_info=True,
            )
            return UnloadableCheck(
                check_cfg,
                interval=self._interval(check_cfg),
                reason=f"Invalid configuration: {e}",
                error_type=CheckFailureKind.INVALID_CONFIG,
            )
        # swallowed-exceptions: one check that fails to load is that check's failed
        # result; a raise here would stop every other check on this agent. Its text
        # can quote a connection string, so the result names its class alone.
        except Exception as e:
            self.logger.exception(
                "Failed to load check",
                extra={"check_name": check_name},
            )
            return UnloadableCheck(
                check_cfg,
                interval=self._interval(check_cfg),
                reason=f"The agent could not load this check: {type(e).__name__}",
                error_type=CheckFailureKind.UNKNOWN_ERROR,
            )
        self.logger.info(
            "Loaded check",
            extra={"check_name": check.name, "check_type": check_type},
        )
        return check

    def _interval(self, check_cfg: dict[str, Any]) -> float:
        """Seconds between the check's runs: its own, or the agent's when it has
        none (the server sends null)."""
        for seconds in (check_cfg.get("interval_seconds"), self.config.get("interval")):
            if isinstance(seconds, int | float) and seconds > 0:
                return seconds
        return _DEFAULT_INTERVAL

    def _transform_check_config(
        self, check_cfg: dict[str, Any], check_type: str, check_name: str
    ) -> dict[str, Any]:
        """
        Transform server check format to agent check format.

        Args:
            check_cfg: Check configuration from server
            check_type: Type of check
            check_name: Name of check (for logging)

        Returns:
            Transformed check configuration for agent

        Raises:
            CheckConfigError: A TCP target with no usable port.
        """
        secrets = GivenSecrets(check_cfg.get("secrets"))
        # Before the check is built or run: a library's error can quote a value.
        hide_in_logs(secrets.values)
        agent_check_cfg = {
            "check_id": check_cfg.get("id"),  # UUID from server
            "name": check_cfg.get("display_name"),  # For logging only
            "check_type": check_type,
            "target": check_cfg.get("target"),
            "interval": self._interval(check_cfg),
            "timeout": check_cfg.get("timeout_seconds") or 5,
            "enabled": check_cfg.get("enabled", True),
            # Read by the executor: retries after a failed attempt, and the wait between.
            "retry_attempts": check_cfg.get("retry_attempts") or 0,
            "retry_interval": check_cfg.get("retry_interval_seconds") or 30,
            # Likewise: the latency a run fails past, however it was answered.
            "latency_fail_ms": check_cfg.get("latency_fail_ms"),
            # The stored secrets the check refers to (`app.checks._secrets`).
            "secrets": secrets,
        }

        # Only add type-specific fields if they exist (not None)
        # HTTP/JSON check fields (the checks read the verb as `method`)
        if check_cfg.get("http_method") is not None:
            agent_check_cfg["method"] = check_cfg["http_method"]
        if check_cfg.get("expected_status") is not None:
            agent_check_cfg["expected_status"] = check_cfg["expected_status"]
        if check_cfg.get("accepted_statuses") is not None:
            agent_check_cfg["accepted_statuses"] = check_cfg["accepted_statuses"]
        if check_cfg.get("assertions") is not None:
            agent_check_cfg["assertions"] = check_cfg["assertions"]
        if check_cfg.get("json_path") is not None:
            agent_check_cfg["json_path"] = check_cfg["json_path"]
        if check_cfg.get("expected_value") is not None:
            agent_check_cfg["expected_value"] = check_cfg["expected_value"]

        # DNS check fields
        if check_cfg.get("record_type") is not None:
            agent_check_cfg["record_type"] = check_cfg["record_type"]
        if check_cfg.get("nameserver") is not None:
            agent_check_cfg["nameserver"] = check_cfg["nameserver"]
        if check_cfg.get("expect_value") is not None:
            agent_check_cfg["expect_value"] = check_cfg["expect_value"]

        # MySQL/Postgres check fields
        if check_cfg.get("connection_string") is not None:
            agent_check_cfg["connection_string"] = check_cfg["connection_string"]
        if check_cfg.get("query") is not None:
            agent_check_cfg["query"] = check_cfg["query"]

        # Synthetic check fields
        if check_cfg.get("script_code") is not None:
            agent_check_cfg["script_code"] = check_cfg["script_code"]
        for field in ("script_params", "script_secrets"):
            if check_cfg.get(field) is not None:
                agent_check_cfg[field] = check_cfg[field]

        if check_type == "tcp":
            agent_check_cfg["target"], agent_check_cfg["port"] = _tcp_endpoint(
                str(check_cfg.get("target") or "")
            )
            agent_check_cfg["tls"] = check_cfg.get("tls") is True

        # Both make HTTPS requests; the certificate is verified when it is not given.
        if check_type in ("http", "json"):
            verify_ssl = check_cfg.get("verify_ssl")
            if verify_ssl is not None:
                agent_check_cfg["verify_ssl"] = verify_ssl
            for field in ("headers", "body", "connect_to"):
                if check_cfg.get(field) is not None:
                    agent_check_cfg[field] = check_cfg[field]
            if check_cfg.get("keep_failed_answer") is not None:
                agent_check_cfg["keep_failed_answer"] = check_cfg["keep_failed_answer"]

        # For DNS checks, ensure port is set (may come from check_config)
        if check_type == "dns":
            dns_port: int | None = check_cfg.get("port")
            if dns_port is not None:
                agent_check_cfg["port"] = dns_port

        return agent_check_cfg
