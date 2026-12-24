"""The HTTP transport a provider posts through: its connections open only on an
address the SSRF settings allow.

A provider's URL is the operator's, like a check target. Its name is resolved once
per connection, off the event loop, and the socket opens on an address that lookup
vetted (`shared.ssrf_http.VettedTransport`), so a name that answers a safe address
when the provider is saved and the metadata address when it sends reaches nothing.
The cloud-metadata range is always refused here, whatever its setting says, as it
was before the settings applied to notifications; private networks follow
`security.block_private_networks`. No proxy from the server's environment is used:
it would resolve the name out of the settings' reach.
"""

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import httpcore

from app.notifications.providers.base import Handover
from app.schemas.setting_schema import NetworkProtection
from app.shared.ssrf import allowed_addresses
from app.shared.ssrf_http import VettedTransport


def vetted_transport(*, verify: bool, network: NetworkProtection) -> VettedTransport:
    """The transport a provider's client sends through under `network`."""
    return VettedTransport(
        verify=verify,
        allowed=partial(
            allowed_addresses,
            block_cloud_metadata=True,
            block_private_networks=network.block_private_networks,
        ),
    )


def noting_steps(
    handover: Handover,
) -> dict[str, Callable[[str, dict[str, Any]], Awaitable[None]]]:
    """The request extensions under which a post's steps are noted in `handover`
    as httpx makes them: the request sent whole, then the answer's status, a 2xx
    alone being a yes.

    An endpoint that ends the connection with no answer, or whose answer is not
    HTTP, did not take the notification: that is what a port in front of a
    stopped app does. One that says nothing in time may have it.
    """

    async def note(step: str, info: dict[str, Any]) -> None:
        if step.endswith("send_request_body.complete"):
            handover.given = True
        elif step.endswith("receive_response_headers.complete"):
            _, status, *_ = info["return_value"]
            handover.taken = 200 <= status < 300
        elif step.endswith("receive_response_headers.failed"):
            silent = (httpcore.TimeoutException, asyncio.CancelledError)
            if not isinstance(info["exception"], silent):
                handover.taken = False

    return {"trace": note}
