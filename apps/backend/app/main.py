"""
LuxSwirl Server API - Main application entry point.

A production-quality SaaS observability monitoring platform for all types of metrics.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from opentelemetry import propagate
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from sqlalchemy.exc import SQLAlchemyError
from starlette.routing import Route

from app.api import api_router
from app.api.audit_middleware import AdminApiAuditMiddleware
from app.background import (
    start_hourly_rebuild_task,
    start_job_purge_task,
    start_session_cleanup_task,
    start_trusted_proxy_refresh_task,
    stop_hourly_rebuild_task,
    stop_job_purge_task,
    stop_session_cleanup_task,
    stop_trusted_proxy_refresh_task,
)
from app.background.alert_decision_worker import (
    start_alert_decision_worker,
    stop_alert_decision_worker,
)
from app.background.alerting_word_worker import (
    start_alerting_word_worker,
    stop_alerting_word_worker,
)
from app.background.alive_call_worker import (
    start_alive_call_worker,
    stop_alive_call_worker,
)
from app.background.maintenance_handlers import (
    register_all as register_maintenance_handlers,
)
from app.background.maintenance_worker import (
    start_maintenance_worker,
    stop_maintenance_worker,
)
from app.background.metrics_export_worker import (
    start_metrics_export,
    stop_metrics_export,
)
from app.background.notification_delivery_worker import (
    start_notification_delivery_worker,
    stop_notification_delivery_worker,
)
from app.cli import bootstrap_on_startup
from app.core import telemetry
from app.core.agent_refusals import AgentRefusalMarkMiddleware
from app.core.config import settings
from app.core.database_tls import what_is_missing
from app.core.default_settings import MIN_RETENTION_DAYS
from app.core.display_settings import update_display_settings
from app.core.exceptions import (
    LuxSwirlException,
    SessionEndedException,
    StoredListUnreadException,
    value_error_message,
)
from app.core.form_charset import require_utf8_form_body
from app.core.library_log import hold_library_lines
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options
from app.core.openapi_operations import operation_id
from app.core.rate_limit import limiter
from app.core.route_urls import bind_route_urls
from app.core.same_origin import SameOriginMiddleware
from app.core.security import signed_out_meanwhile
from app.core.security_headers import SecurityHeadersMiddleware, apply_security_headers
from app.core.telemetry import configure_tracing, shutdown_tracing
from app.core.tracing import (
    UNTRACED_URLS,
    IncomingTraceContext,
    StatementsInATrace,
    read_any_header,
    steps_begin_no_trace,
)
from app.core.trusted_host import AllowedHostsMiddleware
from app.db import worker_session
from app.db.database import AsyncSessionLocal, close_db, engine, init_db
from app.db.db_wait import database_ready, wait_for_database
from app.db.scheduler_init import init_scheduler_defaults
from app.mcp.server import create_mcp_app, mcp_session_manager
from app.notifications.providers.email import EmailNotificationProvider
from app.notifications.providers.homeassistant import HomeAssistantNotificationProvider
from app.notifications.providers.webhook import WebhookNotificationProvider
from app.notifications.registry import NotificationRegistry
from app.schemas.envelope_schema import ERROR_RESPONSES
from app.schemas.health_schema import (
    ApiInfoResponse,
    HealthResponse,
    ReadinessResponse,
)
from app.services.core.agent_run_core_service import AgentRunCoreService
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.services.core.scheduler_core_service import scheduler_service
from app.services.core.schema_revision_core_service import SchemaRevisionCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.shared_script_core_service import SharedScriptCoreService
from app.shared.logger import get_logger
from app.shared.otlp import bound_exporter, refused_settings_said
from app.shared.tracing import exported_attributes
from app.web.exception_handlers import (
    general_exception_handler,
    http_exception_handler,
    install_error_handlers,
)
from app.web.hx_responses import hx_done_without_list
from app.web.render import render_error_response, render_web_error
from app.web.routers.admin_bootstrap_router import router as admin_bootstrap_router
from app.web.routers.agents_router import router as agents_router
from app.web.routers.alerting_router import router as alerting_router
from app.web.routers.alerts_router import router as alerts_router
from app.web.routers.api_activity_router import router as api_activity_router
from app.web.routers.artifacts_router import router as artifacts_router
from app.web.routers.auth_router import router as web_auth_router
from app.web.routers.check_router import router as check_router
from app.web.routers.checks_router import router as checks_router
from app.web.routers.database_health_router import router as database_health_router
from app.web.routers.heartbeat_groups_router import (
    router as heartbeat_groups_router,
)
from app.web.routers.heartbeats_router import router as heartbeats_router
from app.web.routers.import_export_router import router as import_export_router
from app.web.routers.jobs_router import router as jobs_router
from app.web.routers.maintenance_router import router as maintenance_router
from app.web.routers.maintenance_windows_router import (
    router as maintenance_windows_router,
)
from app.web.routers.metrics_router import router as metrics_router
from app.web.routers.notification_logs_router import router as notification_logs_router
from app.web.routers.notification_providers_router import (
    router as notification_providers_router,
)
from app.web.routers.outages_router import router as outages_router
from app.web.routers.profile_router import router as profile_router
from app.web.routers.registration_keys_router import router as registration_keys_router
from app.web.routers.scheduler_router import router as scheduler_router
from app.web.routers.settings_router import router as settings_router
from app.web.routers.shared_scripts_router import router as shared_scripts_router
from app.web.routers.status_pages_router import router as status_pages_router
from app.web.routers.status_router import router as status_router
from app.web.routers.stored_secrets_router import router as stored_secrets_router
from app.web.routers.summary_reports_router import router as summary_reports_router
from app.web.routers.users_router import router as web_users_router
from app.web.templates import templates

# The fleet logging setup, once per process, before anything is served. At import
# time, so the uvicorn --reload worker (which re-imports this module) gets it too.
configure_logging(**logging_options())
hold_library_lines()

# Traces, while OTEL_EXPORTER_OTLP_ENDPOINT names a collector; nothing otherwise, and no
# instrumentation is installed (docs/user-guide/opentelemetry.md). What they may carry:
# app/shared/tracing.py.
bound_exporter(telemetry)
tracer_provider = None
with refused_settings_said("traces"):
    tracer_provider = configure_tracing(
        "luxswirl-server",
        version=settings.app_version,
        environment=settings.server.environment,
        namespace="luxswirl",
        redact=exported_attributes,
        exception_text="withhold",
    )
if tracer_provider is not None:
    propagate.set_global_textmap(IncomingTraceContext())
    read_any_header()
    steps_begin_no_trace(telemetry, tracer_provider)
    # Every request the server makes (a webhook, Home Assistant) is a span.
    HTTPXClientInstrumentor().instrument()
    SQLAlchemyInstrumentor().instrument(
        engine=engine.sync_engine, tracer_provider=StatementsInATrace(tracer_provider)
    )

# How long a stop waits for the requests in flight before it cancels them. Docker
# kills the server ten seconds after it asks it to stop, and the lifespan's own
# shutdown needs what is left: the scheduler's jobs (STOP_JOBS_SECONDS) and leases,
# then the workers (STOP_WORKER_SECONDS).
STOP_REQUESTS_SECONDS = 4
# What is left of it for the last spans, once everything else has stopped.
STOP_TRACING_MILLIS = 500

# Create module-level logger for middleware (before lifespan)
logger = get_logger("luxswirl.server")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Application lifespan manager.

    Handles startup and shutdown events.
    """
    # The database answers before anything else starts (bounded; past the
    # deadline the start fails and the container's restart policy retries).
    await wait_for_database(AsyncSessionLocal)
    # Migrations run at deploy, never here: a database not at this build's head
    # stops the start, naming the command that migrates it.
    async with worker_session() as session:
        await SchemaRevisionCoreService.require_current(session)
    logger = get_logger("luxswirl.server")

    # Startup
    logger.info("Starting LuxSwirl Server API server...")
    logger.info("Environment", extra={"environment": settings.server.environment})
    logger.info("Database", extra={"database_url": settings.database.url})
    if not settings.database.tls and (
        missing := what_is_missing(settings.database.url)
    ):
        logger.warning(
            "The connection to the database leaves this container for another host. %s. "
            "If that is another machine, set DATABASE__TLS=true (docs/deployment/"
            "server.md, A database on another machine)",
            missing,
        )
    logger.info("CORS origins", extra={"cors_origins": settings.server.cors_origins})

    # Initialize database
    await init_db()
    logger.info("Database initialized successfully")

    # Before anything reads or writes an encrypted column: a key that cannot
    # read every stored value stops the server here, naming the rows, whatever
    # state the rest of the data is in.
    async with worker_session() as db:
        await FieldEncryptionCoreService.require_readable(db)

    # The first admin (FLEET-ADMIN-BOOTSTRAP-STANDARD): seeded from INITIAL_ADMIN_*
    # only while the users table is empty, otherwise /setup opens behind a one-time
    # token printed in this log. It owns its own transaction.
    retired = sorted(
        k for k in os.environ if k.upper().startswith("SECURITY__INITIAL_ADMIN_")
    )
    if retired:
        logger.warning(
            "Retired settings are set and ignored: the first admin now comes from "
            "INITIAL_ADMIN_USERNAME / INITIAL_ADMIN_PASSWORD, and only on an empty users "
            "table. Remove them from the env file.",
            extra={"retired_keys": retired},
        )
    if "SECURITY__RATE_LIMIT_ENABLED" in {k.upper() for k in os.environ}:
        logger.warning(
            "SECURITY__RATE_LIMIT_ENABLED is set and ignored: the limits on routes "
            "that check a password or key cannot be switched off. Remove it from "
            "the env file.",
        )
    if settings.server.default_retention_days < MIN_RETENTION_DAYS:
        logger.warning(
            "SERVER__DEFAULT_RETENTION_DAYS is below the fewest days check results "
            "are kept: a new install starts with that minimum",
            extra={"minimum_days": MIN_RETENTION_DAYS},
        )
    await bootstrap_on_startup()

    # Startup runs outside the request lifecycle, so worker_session() owns this
    # transaction: it commits the defaults on a clean exit, rolls back on error.
    async with worker_session() as db:
        # Ensure default settings exist
        await SettingsCoreService.ensure_default_settings(db)
        logger.info("Default settings initialized")

        # Load general settings and update template filter cache
        general_settings = await SettingsCoreService.get_general_settings(db)
        update_display_settings(
            timezone=general_settings.get("timezone"),
            date_format=general_settings.get("date_format"),
            time_format=general_settings.get("time_format"),
        )
        logger.info(
            "Template filters configured",
            extra={"timezone": general_settings.get("timezone")},
        )
        await SettingsCoreService.load_rate_limits(db)
        await SharedScriptCoreService.settle_links(db)
        await AgentRunCoreService.settle_at_start(db)

        # Rebuild Prometheus metrics from database (in-memory collector)
        await MetricsCollectorCoreService.rebuild_from_database(db, lookback_minutes=10)
        logger.info("Prometheus metrics rebuilt from database")

    # In a transaction of its own: a database that refuses a policy still serves.
    try:
        async with worker_session() as db:
            await SettingsCoreService.apply_retention_settings(db)
    # swallowed-exceptions: the policies stay as they were; the maintenance cycle
    # fits the refresh policies again, and the next start tries the rest.
    except Exception:
        logger.exception("Could not apply the retention settings")

    # Register notification providers
    NotificationRegistry.register("email", EmailNotificationProvider)
    NotificationRegistry.register("webhook", WebhookNotificationProvider)
    NotificationRegistry.register("homeassistant", HomeAssistantNotificationProvider)
    logger.info(
        "Registered notification providers",
        extra={"count": NotificationRegistry.count()},
    )

    # Initialize scheduler default job configurations
    async with worker_session() as db:
        await init_scheduler_defaults(db)
        await SettingsCoreService.apply_maintenance_interval(db)
    logger.info("Scheduler defaults initialized")

    # Start background tasks
    start_job_purge_task()
    start_session_cleanup_task()
    start_trusted_proxy_refresh_task()
    start_hourly_rebuild_task()
    register_maintenance_handlers()
    await start_maintenance_worker()
    # Decides the alerts of the results reports queue (alert_decision_queue),
    # and delivers the notifications it decides (notification_logs).
    start_alert_decision_worker()
    start_alive_call_worker()
    start_alerting_word_worker()
    start_notification_delivery_worker()
    start_metrics_export()

    # Start async scheduler
    await scheduler_service.start()

    # The MCP streamable-HTTP session manager must be running for the /mcp mount to
    # answer; it stops when the app does.
    async with mcp_session_manager.run():
        logger.info("MCP session manager started")
        yield

    # Shutdown
    logger.info("Shutting down LuxSwirl Server API server...")

    # Stop async scheduler
    await scheduler_service.stop()

    # Stop background tasks, side by side: each is waited for only so long
    # (STOP_WORKER_SECONDS), and that is what they take together.
    await asyncio.gather(
        stop_maintenance_worker(),
        stop_alert_decision_worker(),
        stop_alive_call_worker(),
        stop_alerting_word_worker(),
        stop_notification_delivery_worker(),
        stop_job_purge_task(),
        stop_session_cleanup_task(),
        stop_trusted_proxy_refresh_task(),
        stop_hourly_rebuild_task(),
        stop_metrics_export(),
    )

    await close_db()
    logger.info("Database connections closed")
    shutdown_tracing(STOP_TRACING_MILLIS)


# Create FastAPI application
app = FastAPI(
    title="LuxSwirl Server API",
    description="A production-quality SaaS observability monitoring platform for all types of metrics",
    version=settings.app_version,
    lifespan=lifespan,
    # OpenAPI operationIds from the handler, not the route name (app/core/openapi_operations.py).
    generate_unique_id_function=operation_id,
    # Before any route runs: a multipart body is UTF-8 (app/core/form_charset.py).
    dependencies=[Depends(require_utf8_form_body)],
    docs_url="/docs" if settings.server.environment != "production" else None,
    redoc_url="/redoc" if settings.server.environment != "production" else None,
    openapi_url=(
        "/openapi.json" if settings.server.environment != "production" else None
    ),
    # Every 4XX/5XX answer of the JSON API is the one error model (ErrorResponse).
    responses=ERROR_RESPONSES,
    # A later FastAPI exports traces by itself unless told not to, past our redactor.
    telemetry={"auto_configure": False},
)


# Tracing: a span for each request.
if tracer_provider is not None:
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls=UNTRACED_URLS, exclude_spans=["receive", "send"]
    )


# Rate Limiting
app.state.limiter = limiter


# CORS middleware
# Validate CORS configuration for production
if settings.server.environment == "production":
    if not settings.server.cors_origins:
        logger.error(
            "CORS CONFIGURATION REQUIRED: SERVER__CORS_ORIGINS must be set in production. "
            "Example: SERVER__CORS_ORIGINS='[\"https://your-domain.com:9000\"]'"
        )
        raise ValueError("CORS origins not configured for production")

    if "*" in settings.server.cors_origins and settings.server.cors_credentials:
        logger.error(
            "INSECURE CONFIGURATION: allow_origins=['*'] with allow_credentials=True "
            "is not allowed in production. Set SERVER__CORS_ORIGINS to specific domains."
        )
        raise ValueError("Insecure CORS configuration detected in production mode")

    if not settings.security.auth_enabled:
        logger.error(
            "INSECURE CONFIGURATION: auth_enabled=False disables ALL authentication "
            "(API, agent, registration). It must not be used in production."
        )
        raise ValueError("auth_enabled=False is not allowed in production")

# The admin API's call audit: added first, so it is the innermost layer, around the
# routes, and records the status they answered (app/api/audit_middleware.py).
app.add_middleware(AdminApiAuditMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.server.cors_origins,
    allow_credentials=settings.server.cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Security headers middleware
app.add_middleware(SecurityHeadersMiddleware)

# Cross-site guard (FLEET-AUTH-SESSION-STANDARD §5): a browser POST/PUT/PATCH/DELETE from
# another site is refused before any route runs, so a hostile page cannot sign a visitor
# into another account or sign them out. The app's own hosts are ALLOWED_HOSTS plus the
# hosts the operator allowed as CORS origins (a web UI served from another domain).
# Requests without browser headers (the agent, webhooks, the CLI) pass.
app.add_middleware(
    SameOriginMiddleware,
    allowed_hosts=settings.same_origin_hosts,
)
# Just outside the guard: its 403 on an agent-protocol path carries the refusal mark
# the agent believes (app/core/agent_refusals.py), as every route's refusal does.
app.add_middleware(AgentRefusalMarkMiddleware)


# Exception handlers
@app.exception_handler(LuxSwirlException)
async def luxswirl_exception_handler(
    request: Request, exc: LuxSwirlException
) -> Response:
    """Render a LuxSwirl domain exception (content-negotiated)."""
    get_logger("luxswirl.server").warning(
        "LuxSwirl exception",
        extra={"exception_message": exc.message, "details": exc.details},
    )
    response = render_error_response(
        request,
        exc.status_code,
        exc.message,
        error_code=exc.error_code,
        detail=exc.details or None,
    )
    response.headers.update(exc.headers)
    return response


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError) -> Response:
    """Service-layer validation raises bare ValueError: a client error (400), answered
    as any HTTPException is."""
    message = value_error_message(exc)
    get_logger("luxswirl.server").warning(
        "Value error", extra={"error_message": message}
    )
    return await http_exception_handler(
        request, HTTPException(status.HTTP_400_BAD_REQUEST, detail=message)
    )


@app.exception_handler(SessionEndedException)
async def session_ended_handler(
    request: Request, exc: SessionEndedException
) -> Response:
    """A request whose session ended while it ran wrote nothing: the visitor is signed
    out."""
    return await http_exception_handler(request, await signed_out_meanwhile(request))


@app.exception_handler(StoredListUnreadException)
async def stored_list_unread_handler(
    _request: Request, exc: StoredListUnreadException
) -> Response:
    """Raised, so that the request's own transaction, which the database may have failed,
    is rolled back; what was asked for was committed before it."""
    return hx_done_without_list(exc.message)


@app.exception_handler(SQLAlchemyError)
@app.exception_handler(OSError)
async def unexpected_exception_handler(request: Request, exc: Exception) -> Response:
    """A failed statement, or a connection that could not be made (asyncpg's own error
    while the database restarts, which SQLAlchemy does not wrap): logged and answered as
    every unexpected error is, but an HTMX request's target stays as it was, so an
    element that polls goes on polling."""
    response = await general_exception_handler(request, exc)
    if request.headers.get("HX-Request") == "true":
        response.headers["HX-Reswap"] = "none"
    return response


# Mount static files (package-relative so it resolves regardless of CWD).
# Fleet-canonical location: app/static/, a sibling of app/templates/.
_APP_DIR = Path(__file__).parent
_static_files = StaticFiles(directory=str(_APP_DIR / "static"))
# The same files under a release's own path: a script's imports carry no `?v=`, so a
# page loads one that has any from here, and its relative imports follow.
app.mount("/static/v/{release}", _static_files, name="static_release")
app.mount("/static", _static_files, name="static")

# MCP server for AI agents: authenticates by the user's lsw_ API token (app/mcp/).
# Served at /mcp exactly as well as under it: a client configured without the
# trailing slash would otherwise get a redirect, which many drop the token across.
_mcp_app = create_mcp_app()
app.router.routes.append(
    Route("/mcp", endpoint=_mcp_app, methods=["POST"], name="mcp.call")
)
app.mount("/mcp", _mcp_app, name="mcp_mount")

# Include routers
app.include_router(metrics_router)  # Prometheus metrics (root level /metrics)
app.include_router(api_router)  # JSON API routes
app.include_router(web_auth_router)  # Web UI - auth (login/logout)
app.include_router(admin_bootstrap_router)  # Web UI - first-admin /setup (token-gated)
app.include_router(profile_router)  # Web UI - user profile
app.include_router(status_router)  # Web UI - status page
app.include_router(check_router)  # Web UI - check details
app.include_router(agents_router)  # Web UI - agents
app.include_router(checks_router)  # Web UI - checks management
app.include_router(heartbeats_router)  # Web UI - heartbeats
app.include_router(heartbeat_groups_router)  # Web UI - heartbeat groups
app.include_router(artifacts_router)  # Web UI - artifacts viewing
app.include_router(status_pages_router)  # Web UI - status pages management
app.include_router(import_export_router)  # Web UI - import/export
app.include_router(settings_router)  # Web UI - settings
app.include_router(database_health_router)  # Web UI - database health
app.include_router(web_users_router)  # Web UI - user management
app.include_router(notification_providers_router)  # Web UI - notification providers
app.include_router(registration_keys_router)  # Web UI - registration keys
app.include_router(stored_secrets_router)  # Web UI - stored secrets
app.include_router(shared_scripts_router)  # Web UI - shared scripts
app.include_router(alerting_router)
app.include_router(alerts_router)  # Web UI - alerts
app.include_router(maintenance_windows_router)  # Web UI - maintenance windows
app.include_router(summary_reports_router)  # Web UI - summary reports by email
app.include_router(outages_router)  # Web UI - outages
app.include_router(notification_logs_router)  # Web UI - notification logs
app.include_router(jobs_router)  # Web UI - jobs management
app.include_router(maintenance_router)  # Web UI - maintenance job status polling
app.include_router(scheduler_router)  # Web UI - scheduler admin
app.include_router(api_activity_router)  # Web UI - MCP and admin API activity
# Code with no request (an MCP tool) resolves a route's path by its name.
bind_route_urls(app)

# The one error handler (app/web/exception_handlers.py, luxarch --emit
# exception-handler): every unexpected 500, failed validation, HTTPException and
# rate limit, on the app and every mounted sub-app (the MCP app among them),
# answered by request type: the JSON API's one error model, else the app's own
# web answer (an HTMX toast or the error page) and the error templates.
app.state.templates = templates
app.state.render_web_error = render_web_error
install_error_handlers(app, headers=apply_security_headers)


# Health check endpoint
@app.get(
    "/health",
    tags=["Health"],
    response_model=HealthResponse,
    name="health.show",
    summary="Health Check",
)
async def health_check() -> HealthResponse:
    """
    Health check endpoint.

    Returns the current status of the API.
    """
    return HealthResponse(
        status="healthy",
        version=settings.app_version,
        commit=settings.build_commit,
        environment=settings.server.environment,
    )


# Readiness: what the container's healthcheck probes. A 503 while the database
# does not answer, so the container reads unhealthy instead of serving 500s.
@app.get(
    "/health/ready",
    tags=["Health"],
    response_model=ReadinessResponse,
    name="health.ready",
    summary="Readiness Check",
)
async def health_ready() -> ReadinessResponse:
    """Readiness: the database answered a ping within its bound."""
    ready = await database_ready(AsyncSessionLocal)
    if not ready.ok:
        logger.warning("readiness: %s", ready.reason)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=ready.detail
        )
    return ReadinessResponse(status="ready", commit=settings.build_commit)


# Trusted hosts: added last (after every other middleware, and after the
# health routes it names), so it is the outermost layer and a forged Host is refused with
# 400 before any other middleware or route sees the request (FLEET-BUILD-DEPLOY-STANDARD).
app.add_middleware(
    AllowedHostsMiddleware,
    allowed_hosts=settings.allowed_hosts,
    # The container healthcheck's probes, sent to 127.0.0.1 from inside it.
    health_paths=(
        app.url_path_for("health.show"),
        app.url_path_for("health.ready"),
    ),
    # No www redirect: it builds an http:// URL without the port, while nginx
    # serves TLS on 9000, so the redirect would land nowhere.
    www_redirect=False,
)


# Root API endpoint (only for /api prefix)
@app.get(
    "/api",
    tags=["Root"],
    response_model=ApiInfoResponse,
    name="api.root.show",
    summary="Api Root",
)
async def api_root() -> ApiInfoResponse:
    """
    API root endpoint.

    Returns basic API information.
    """
    return ApiInfoResponse(
        name="LuxSwirl Server API",
        description="A production-quality SaaS observability monitoring platform",
        version=settings.app_version,
        docs="/docs" if settings.server.environment != "production" else None,
    )


if __name__ == "__main__":
    # The image's start (`python -m app.main`): one process, the server as PID 1.
    # log_config=None: the app's configure_logging() is the one logging setup;
    # uvicorn's own text config would replace it in the process it starts.
    # The app object, not "app.main:app": run as __main__, a string would import
    # this module a second time and build a second app and metrics registry.
    uvicorn.run(
        app,
        host=settings.server.host,
        port=settings.server.port,
        # log_level=None as well: uvicorn would set its loggers to the one level, its
        # access log included, which the levels above keep off: it writes each request's
        # path and query whole. LOG_MODULE_LEVELS turns it on.
        log_level=None,
        log_config=None,
        timeout_graceful_shutdown=STOP_REQUESTS_SECONDS,
        # No page or API here is a websocket: a handshake is answered as any GET is.
        ws="none",
        # A request that follows another on its connection begins inside that one's
        # context, and would be filed as a step of its trace.
        reset_contextvars=tracer_provider is not None,
    )
