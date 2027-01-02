"""The Prometheus scrape: whether it is served, its optional bearer token, and the
exposition (the /metrics web router renders what this returns)."""

import hmac
from dataclasses import dataclass, replace

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.services.core.settings_core_service import SettingsCoreService


@dataclass(frozen=True)
class ScrapeRules:
    """Whether /metrics is served, and to whom."""

    enabled: bool
    auth_required: bool
    bearer_token: str
    # False for those of an earlier scrape.
    read_now: bool = True


# What the last scrape that had a database connection read.
last_rules: ScrapeRules | None = None


async def _rules(db: AsyncSession) -> ScrapeRules:
    """The settings as stored, or those read last while the pool gives no connection:
    what is told then is the pool's figures alone.

    Raises:
        HTTPException: 503 when no scrape has read them yet.
    """
    global last_rules
    if not await MetricsCollectorCoreService.can_refresh(db):
        if last_rules is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No database connection is free",
            )
        return replace(last_rules, read_now=False)
    last_rules = ScrapeRules(
        enabled=await SettingsCoreService.get_setting(db, "metrics.enabled", True),
        auth_required=await SettingsCoreService.get_setting(
            db, "metrics.auth_required", False
        ),
        bearer_token=str(
            await SettingsCoreService.get_setting(db, "metrics.bearer_token", "")
        ),
    )
    return last_rules


def _is_token(authorization: str | None, configured: str) -> bool:
    """Whether the header carries the configured token, the one credential, compared in
    constant time and as bytes: a str `compare_digest` raises on a non-ASCII header
    value, which would answer 500 instead of 401."""
    if not configured or not authorization or not authorization.startswith("Bearer "):
        return False
    token = authorization.removeprefix("Bearer ")
    return hmac.compare_digest(token.encode(), configured.encode())


class MetricsViewService:
    """Builds the /metrics answer."""

    @staticmethod
    @spanned()
    async def build_exposition(
        db: AsyncSession, authorization: str | None
    ) -> bytes | None:
        """The Prometheus text exposition, or None while the endpoint is off
        (`metrics.enabled`). With `metrics.auth_required` the configured bearer
        token is the one credential. While every database connection is in use, the
        connection pool's own figures alone.

        Raises:
            HTTPException: 401 with `WWW-Authenticate: Bearer` for a missing or
                wrong token; 503 while no connection is free, before any scrape
                has read those settings.
        """
        rules = await _rules(db)
        # Judged alike either way, by the rules the last scrape read while no
        # connection is to be had.
        if not rules.enabled:
            return None
        if rules.auth_required and not _is_token(authorization, rules.bearer_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid bearer token"
                if authorization
                else "Metrics authentication required. Configure in Settings > Registration Keys.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not rules.read_now:
            return MetricsCollectorCoreService.generate_pool()
        # Which agents are up goes by the time now, not by when each was last heard.
        await MetricsCollectorCoreService.refresh_agent_status(db)
        return MetricsCollectorCoreService.generate()
