"""The Prometheus scrape: whether it is served, its optional bearer token, and the
exposition (the /metrics web router renders what this returns)."""

import hmac

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.services.core.settings_core_service import SettingsCoreService


class MetricsViewService:
    """Builds the /metrics answer."""

    @staticmethod
    async def build_exposition(
        db: AsyncSession, authorization: str | None
    ) -> bytes | None:
        """The Prometheus text exposition, or None while the endpoint is off
        (`metrics.enabled`). With `metrics.auth_required` the configured bearer
        token is the one credential, compared in constant time.

        Raises:
            HTTPException: 401 with `WWW-Authenticate: Bearer` for a missing or
                wrong token.
        """
        # Check if metrics endpoint is enabled
        metrics_enabled = await SettingsCoreService.get_setting(
            db, "metrics.enabled", True
        )
        if not metrics_enabled:
            # Return plain 404 as if endpoint doesn't exist
            return None

        # Get metrics settings from database
        auth_required = await SettingsCoreService.get_setting(
            db, "metrics.auth_required", False
        )
        configured_token = await SettingsCoreService.get_setting(
            db, "metrics.bearer_token", ""
        )

        # Check if auth is required
        if auth_required:
            if not authorization:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Metrics authentication required. Configure in Settings > Registration Keys.",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            # Parse authorization header
            authenticated = False

            # Try Bearer token
            if authorization.startswith("Bearer "):
                token = authorization[7:]  # Remove "Bearer " prefix

                # The configured metrics token is the only credential — constant-time.
                # Compared as bytes: a str compare_digest raises on a non-ASCII
                # header value, which would answer 500 instead of 401.
                if configured_token and hmac.compare_digest(
                    token.encode(), str(configured_token).encode()
                ):
                    authenticated = True

            # Reject if no valid auth method worked
            if not authenticated:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid bearer token",
                    headers={"WWW-Authenticate": "Bearer"},
                )

        # Refresh agent up/down status based on current time vs last_seen
        # This ensures Prometheus always gets current agent state
        await MetricsCollectorCoreService.refresh_agent_status(db)

        return MetricsCollectorCoreService.generate()
