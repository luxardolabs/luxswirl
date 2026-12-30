"""
Prometheus metrics endpoint mounted at /metrics (standard scrape path).

Uses in-memory metrics collector for instant response (<1ms, no DB queries).
Auth is configurable via Settings (public by default; bearer token if enabled).

Served at the root `/metrics` path, outside the versioned JSON API (/api/v1):
a Prometheus scrape is text, not the API's envelope, and the API's contract
covers only /api/v1. A web router, so the logic is its view service's
(`MetricsViewService`).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.openapi_operations import HandlerNamedRoute
from app.core.rate_limit import api_rate_limit, limiter
from app.db import get_db
from app.services.views.metrics_view_service import MetricsViewService

router = APIRouter(route_class=HandlerNamedRoute, tags=["Metrics"])


@router.get(
    "/metrics",
    summary="Prometheus metrics endpoint",
    description="Export metrics in Prometheus text format (optional auth)",
    response_class=Response,
    name="metrics.show",
)
@limiter.limit(api_rate_limit)
async def get_metrics(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> Response:
    """
    Get Prometheus-formatted metrics from in-memory collector.

    Authentication:
    - By default: PUBLIC (no auth required) - standard for Prometheus
    - If enabled in settings: requires bearer token
    - Configure via Settings > Registration Keys > Prometheus Metrics

    Performance:
    - <1ms response time, no database queries
    - Metrics updated in real-time as check results arrive
    - On startup: rebuilds from last 10 minutes of database

    Prometheus scrape config (no auth):
    ```yaml
    scrape_configs:
      - job_name: 'luxswirl'
        scheme: https
        static_configs:
          - targets: ['luxswirl.example.com:9000']
    ```

    Prometheus scrape config (Bearer token):
    ```yaml
    scrape_configs:
      - job_name: 'luxswirl'
        scheme: https
        static_configs:
          - targets: ['luxswirl.example.com:9000']
        bearer_token_file: /etc/prometheus/luxswirl-token.txt
    ```

    Exported metrics include:

    Per-check (labels: agent, check, type, target):
    - luxswirl_check_success - Check success/failure (1/0)
    - luxswirl_check_up - Check reporting status (1/0)
    - luxswirl_check_latency_seconds - Check latency
    - luxswirl_check_last_execution_time - Last execution timestamp
    - luxswirl_check_http_status_code - HTTP status codes
    - luxswirl_check_dns_ttl - DNS record TTL
    - luxswirl_check_dns_record_count - DNS records returned
    - luxswirl_check_db_connection_latency_seconds - DB connection time
    - luxswirl_check_db_query_latency_seconds - DB query time
    - luxswirl_check_db_row_count - Rows returned

    Per-agent (label: agent):
    - luxswirl_agent_up - Agent online status (1/0)
    - luxswirl_agent_last_seen - Last seen timestamp
    - luxswirl_agent_cpu_percent / memory_mb / queue_depth - Resource usage
    - luxswirl_agent_subprocesses / open_file_descriptors / file_descriptor_limit - What the agent holds
    - luxswirl_agent_container_processes / container_process_limit - Its container's processes and threads, and their limit
    - luxswirl_agent_stored_reports / dead_letters - Report batches still on the agent's disk: waiting, refused for good
    - luxswirl_agent_checks_executed_total / succeeded_total / failed_total - Counters
    - luxswirl_agent_errors_total / warnings_total - Error counters

    System aggregates (refreshed every 5 minutes):
    - luxswirl_database_size_bytes - Total DB size
    - luxswirl_database_compression_ratio - Fraction of TimescaleDB chunks compressed (0-1)
    - luxswirl_total_agents / luxswirl_active_agents - Registered vs reporting
    - luxswirl_total_checks / luxswirl_active_checks - Configured vs assigned to active agents
    - luxswirl_check_results_total_approx - Approximate row count of check_results hypertable

    The server's pool of database connections (read as the scrape asks):
    - luxswirl_database_pool_max_connections / connections_in_use / connections_idle - The most it may hold, held now, open and free

    While the pool is full, a scrape waits 5 seconds for a connection and then
    answers with the pool's figures alone.

    Operational state (refreshed every 60 seconds):
    - luxswirl_alerts_enabled - Number of alert rules enabled
    - luxswirl_jobs_status_count{status} - Jobs in each lifecycle state
    - luxswirl_notifications_total{status} - Notification log counts by status
    - luxswirl_server_uptime_seconds - Seconds since server process started
    """
    exposition = await MetricsViewService.build_exposition(db, authorization)
    if exposition is None:
        # Off: a plain 404, as if the endpoint did not exist.
        return Response(status_code=404)
    return Response(
        content=exposition,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
