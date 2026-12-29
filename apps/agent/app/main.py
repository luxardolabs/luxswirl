"""
Entrypoint for the LuxSwirl Agent (`python -m app.main`).

Luxardo Labs LuxSwirl - A distributed health monitoring system.
"""

import argparse
import asyncio
import logging
import os
import resource
import signal
import sys
import time
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

import yaml

from app.agent.core import LuxSwirlAgent
from app.agent.emergency_alert import EmergencySettings, take_settings
from app.agent.install_key import EncryptionKeyError
from app.agent.server_api import server_origin
from app.checks.dns import DNSCheck
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.checks.mysql import MySQLCheck
from app.checks.ping import PingCheck
from app.checks.postgres import PostgreSQLCheck
from app.checks.synthetic import SyntheticCheck
from app.checks.tcp import TCPCheck
from app.core import telemetry
from app.core.logging_config import configure_logging
from app.core.telemetry import (
    configure_tracing,
    current_trace_ids,
    shutdown_tracing,
)
from app.core.tracing import name_traces_to_the_server
from app.shared.config import get_config, load_config_file, validate_config
from app.shared.jobs.network_discover import NetworkDiscoverJob
from app.shared.jobs.network_scan import NetworkScanJob
from app.shared.log_redaction import scrub
from app.shared.logger import THIRD_PARTY_LEVELS, get_logger
from app.shared.otlp import bound_exporter, refused_settings_said
from app.shared.tracing import exported_attributes


def _resolve_version() -> str:
    """Resolve the agent version from the single source of truth.

    The repo-root VERSION file is the only version literal (repo.version_single_source):
    it is baked into the image as APP_VERSION at build time, and is readable from the
    installed distribution metadata otherwise. Never a hardcoded literal, which drifts.
    """
    stamped = os.environ.get("APP_VERSION")
    if stamped:
        return stamped
    try:
        return package_version("luxswirl-agent")
    except PackageNotFoundError:
        return "dev"


__version__ = _resolve_version()

# The open files the agent asks for: far more than its checks and one scan hold at once.
OPEN_FILES = 65536

# The fleet logging setup, once per process, at import: before the first line is
# logged. LOG__LEVEL (the server's spelling, kept for existing deployments), else
# the module reads LOG_LEVEL (default INFO); `--debug` lowers it in main().
configure_logging(
    service="luxswirl-agent",
    version=__version__,
    level=os.environ.get("LOG__LEVEL"),
    levels=THIRD_PARTY_LEVELS,
    redact=scrub,
    trace_ids=current_trace_ids,
)
# Traces, while OTEL_EXPORTER_OTLP_ENDPOINT names a collector; nothing otherwise
# (docs/user-guide/opentelemetry.md). What they may carry: app/shared/tracing.py.
bound_exporter(telemetry)
with refused_settings_said("traces"):
    tracer_provider = configure_tracing(
        "luxswirl-agent",
        version=__version__,
        namespace="luxswirl",
        redact=exported_attributes,
        exception_text="withhold",
    )
    if tracer_provider is not None:
        name_traces_to_the_server()

# How long the last spans may take to go: a stop has Docker's 10 s in all, and the
# results come first (`SEND_WITHIN_SECONDS`).
_LAST_SPANS_SECONDS = 3.0
_STOP_ENDS_AFTER_SENDING = 1.0


async def main() -> int:
    """Main entry point for the LuxSwirl Agent application."""
    # Set up argument parser
    parser = argparse.ArgumentParser(description="Luxardo Labs LuxSwirl Agent")
    parser.add_argument("-c", "--config", help="Path to config file (JSON or YAML)")
    parser.add_argument(
        "-v", "--version", action="store_true", help="Show version and exit"
    )
    parser.add_argument(
        "--validate-only", action="store_true", help="Validate config and exit"
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")

    args = parser.parse_args()

    logger = get_logger("luxswirl")
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
        logger.debug("Debug logging enabled")

    # Show version and exit if requested
    if args.version:
        print(f"Luxardo Labs LuxSwirl Agent v{__version__}")
        return 0

    # Create agent variable in outer scope for shutdown handling
    agent = None

    try:
        # First: it takes what it reads out of the environment.
        emergency, usable = _emergency_settings(logger)
        config = _effective_config(args.config, logger)
        if config is None or not _config_is_valid(config, logger) or not usable:
            logger.error("Configuration is invalid")
            return 1
        if args.validate_only:
            logger.info("Configuration validated successfully")
            return 0

        # Create agent instance
        agent = LuxSwirlAgent(config, emergency)

        # Register check types
        agent.register_check_type("dns", DNSCheck)
        agent.register_check_type("http", HTTPCheck)
        agent.register_check_type("mysql", MySQLCheck)
        agent.register_check_type("ping", PingCheck)
        agent.register_check_type("postgres", PostgreSQLCheck)
        agent.register_check_type("tcp", TCPCheck)
        agent.register_check_type("json", JSONCheck)
        agent.register_check_type("synthetic", SyntheticCheck)

        # Register job types
        agent.register_job_type(NetworkScanJob)
        agent.register_job_type(NetworkDiscoverJob)

        # Run the agent
        logger.info(
            "Starting LuxSwirl Agent",
            extra={
                "version": __version__,
                "open_files_limit": _raise_open_files_limit(),
            },
        )
        _install_signal_handlers(agent, logger)
        try:
            ran = await agent.run()
        finally:
            shutdown_tracing(_time_for_last_spans(agent))
        if not ran:
            # It could not register: exit non-zero, so a supervisor sees the
            # failure rather than a clean stop.
            return 1

    except EncryptionKeyError:
        # The agent stops rather than register again over credentials it
        # cannot read: the error names the key file and what to do.
        logger.exception("The agent cannot use its encryption key")
        return 1
    except Exception:
        logger.exception("Unhandled exception")
        if agent:
            try:
                await agent.shutdown()
            # swallowed-exceptions: already unwinding an unhandled exception — a failed shutdown must not replace it
            except Exception:
                # Already unwinding an unhandled exception; a failed shutdown
                # must not replace it, but it still gets recorded.
                logger.exception("Shutdown failed while handling a crash")
        return 1

    return 0


def _time_for_last_spans(agent: LuxSwirlAgent) -> int:
    """The milliseconds the stop has left for the spans still held, once the results
    are sent or stored."""
    seconds = _LAST_SPANS_SECONDS
    if agent.reporter.stop_by is not None:
        left = agent.reporter.stop_by + _STOP_ENDS_AFTER_SENDING - time.monotonic()
        seconds = min(seconds, max(0.1, left))
    return int(seconds * 1000)


def _effective_config(config_file: str | None, logger: Any) -> dict[str, Any] | None:
    """The config the agent runs: the defaults (with the environment), overlaid by
    the `--config` file when one is given. None, with the reason logged, when the
    file is missing, does not parse, or does not hold a mapping.
    """
    config = get_config("agent")
    if not config_file:
        logger.info("Using default configuration")
        return config

    config_path = Path(config_file)
    # blocking-io: one stat at process startup, before any check is
    # scheduled — there is no concurrent work on the loop to stall.
    if not config_path.exists():
        logger.error("Config file not found", extra={"config_path": str(config_path)})
        return None

    logger.info("Loading configuration", extra={"config_path": str(config_path)})
    try:
        loaded = load_config_file(config_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.exception(
            "Config file cannot be read",
            extra={"config_path": str(config_path), "error_type": type(exc).__name__},
        )
        return None
    config.update(loaded)
    return config


def _emergency_settings(logger: Any) -> tuple[EmergencySettings | None, bool]:
    """The agent's own alerts, as the environment sets them, and whether that can be
    used; a refusal is logged, naming the variable."""
    try:
        return take_settings(), True
    except ValueError as exc:
        logger.exception(
            "Invalid emergency alert settings",
            extra={"error_type": type(exc).__name__},
        )
        return None, False


def _config_is_valid(config: dict[str, Any], logger: Any) -> bool:
    """Whether the agent can run `config`: its server address is one the agent
    connects to (`server_origin`: no path, credentials or bad port, HTTPS to an
    external host) and `validate_config` passes. Each refusal is logged.
    """
    try:
        server_origin(config.get("server_url", ""))
    except ValueError as exc:
        logger.exception("Invalid server_url", extra={"error_type": type(exc).__name__})
        return False
    return validate_config(config, "agent")


def _raise_open_files_limit() -> int:
    """Raise this process's open-files limit as far as its hard limit allows, and return it.

    Every check and scan holds files (a socket, a running ping). Containers usually start with a
    limit of 1,024 under a far higher hard one, and a check that cannot open a file fails as if
    its target were down.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = OPEN_FILES if hard == resource.RLIM_INFINITY else min(OPEN_FILES, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        return wanted
    return soft


def _install_signal_handlers(agent: LuxSwirlAgent, logger: Any) -> None:
    """Install SIGTERM/SIGINT on the RUNNING loop so shutdown drains cleanly.

    `signal.signal` raising KeyboardInterrupt from a sync handler interrupts asyncio at
    an arbitrary await point, so in-flight checks and queued results are lost rather than
    drained. `loop.add_signal_handler` schedules the shutdown ON the loop: it clears the
    agent's `running` flag, the main loop exits within one tick, and the reporter flushes.
    Windows' proactor loop implements no add_signal_handler, hence the suppress.
    """
    loop = asyncio.get_running_loop()
    # Hold a strong reference: a bare create_task() is only weakly referenced by the loop,
    # so the shutdown task can be garbage-collected mid-drain.
    shutdown_tasks: set[asyncio.Task[None]] = set()

    def request_shutdown(signame: str) -> None:
        logger.info("Shutdown signal received, draining", extra={"signal": signame})
        task = loop.create_task(agent.shutdown())
        shutdown_tasks.add(task)
        task.add_done_callback(shutdown_tasks.discard)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, request_shutdown, sig.name)
        except NotImplementedError:
            # Unavailable on some platforms (Windows): the agent then stops
            # without draining its queue on that signal, which is worth saying.
            logger.warning(
                "Signal handler unavailable: no graceful drain on this signal",
                extra={"signal": sig.name},
            )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
