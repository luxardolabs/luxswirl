"""The bare call that says the server is alive: a POST with no body, on an address the
SSRF settings allow."""

import asyncio

import httpx

from app.core.check_target_validator import blocked_target_error
from app.notifications.providers._vetted_http import vetted_transport
from app.schemas.setting_schema import NetworkProtection
from app.shared.ssrf import SsrfBlockedError

# For each step, and for all of them: an answer that comes a byte at a time ends too.
CALL_TIMEOUT_SECONDS = 10.0
WHOLE_CALL_SECONDS = 30.0


async def call_outside(url: str, network: NetworkProtection) -> str | None:
    """POST to `url`: why it failed, in words that never quote it (its path can be a
    credential), or None when it took the call. A redirect is not followed, and is no
    yes."""
    try:
        async with (
            asyncio.timeout(WHOLE_CALL_SECONDS),
            httpx.AsyncClient(
                transport=vetted_transport(verify=True, network=network),
                timeout=CALL_TIMEOUT_SECONDS,
            ) as client,
            client.stream(
                "POST", url, headers={"User-Agent": "LuxSwirl-Monitor/1.0"}
            ) as response,
        ):
            response.raise_for_status()
    except SsrfBlockedError as e:
        return str(blocked_target_error(e))
    except httpx.HTTPStatusError as e:
        return f"HTTP {e.response.status_code}"
    # swallowed-exceptions: the failure is the call's outcome, recorded and shown
    except Exception as e:
        return type(e).__name__
    return None
