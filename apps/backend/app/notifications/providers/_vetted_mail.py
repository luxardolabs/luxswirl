"""The connection a mail provider sends through: it opens only on an address the SSRF
settings allow (`app.shared.vetted_mail`).

The settings apply as they do to a webhook (`_vetted_http`): the cloud-metadata range is
always refused, private networks follow `security.block_private_networks`.
"""

import asyncio
from functools import partial

from app.core.check_target_validator import blocked_target_error
from app.schemas.setting_schema import NetworkProtection
from app.shared import vetted_mail
from app.shared.ssrf import SsrfBlockedError, allowed_addresses


class VettedSMTP(vetted_mail.VettedSMTP):
    """The client, its addresses judged under `network`."""

    network: NetworkProtection

    async def allowed(self, host: str) -> list[str]:
        """The addresses of `host` the settings allow.

        Raises:
            CheckTargetBlockedError: The settings refuse every one.
        """
        try:
            return await asyncio.to_thread(
                partial(
                    allowed_addresses,
                    host,
                    block_cloud_metadata=True,
                    block_private_networks=self.network.block_private_networks,
                )
            )
        except SsrfBlockedError as e:
            raise blocked_target_error(e) from e
