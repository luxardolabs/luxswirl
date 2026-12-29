"""
Agent install core service - the compose file and the steps for an agent on another
machine.

It says nothing a signed-in user cannot read in the guide but the server's own address,
and never a registration key.
"""

from app.core.agent_install import (
    KEY_VARIABLE,
    agent_compose,
    agent_image,
    refused_over_http,
    server_address,
)
from app.core.config import settings
from app.core.exceptions import ValidationException
from app.schemas.agent_install_schema import AgentInstall
from app.shared.secret_reference import Origin

_DEFAULT_PORTS = frozenset({80, 443})

_STEPS = [
    "An admin makes a registration key: Settings, Registration Keys, or "
    "create_registration_key.",
    "On the new machine, save `compose` as compose.yml and write the key in place of "
    f"the one it shows for {KEY_VARIABLE}.",
    "Run `docker compose up -d` beside it.",
    "The agent appears as pending. Approve it (the Agents page, or approve_agent), then "
    "give it a name and its site's tags (update_agent).",
    "Scan its network (create_job with network_scan), then make the checks "
    "(create_checks_from_job).",
]


class AgentInstallCoreService:
    """Say how to install an agent of this release."""

    @staticmethod
    def install(
        reached_at: str, *, server_url: str | None = None, agent_name: str | None = None
    ) -> AgentInstall:
        """How to install an agent that reports to `server_url`, or to `reached_at`, the
        address the caller reached this server at. A blank `server_url` is none.

        Raises:
            ValidationException: `server_url` is no server's address
        """
        given = (server_url or "").strip()
        try:
            address = server_address(given or reached_at)
        except ValueError as e:
            raise ValidationException(str(e)) from e
        warnings = []
        if not given:
            warnings.append(
                "server_url is the address this call was made to. Name another when the "
                "new machine reaches the server by a different one."
            )
            # What a front that drops the port looks like: the two cannot be told apart.
            port = Origin.parse(address).port
            if port in _DEFAULT_PORTS:
                warnings.append(
                    f"It means port {port}, since the call named none that reached this "
                    "server. If you open LuxSwirl at another port, what stands in front "
                    "of it does not pass the port on: give server_url with it."
                )
        if refused_over_http(address):
            warnings.append(
                "The agent does not start with this server_url: it sends its key over "
                "plain HTTP only to an address of its own network. Give the server "
                "HTTPS."
            )
        elif address.startswith("https://"):
            warnings.append(
                "The new machine must trust the server's certificate; a self-signed one "
                "needs the steps under 'Agents and a private certificate' in the Nginx "
                "and SSL guide."
            )
        version = settings.app_version
        return AgentInstall(
            image=agent_image(version),
            version=version,
            server_url=address,
            key_variable=KEY_VARIABLE,
            network_mode="host",
            data_volume="/app/data",
            compose=agent_compose(version, address, agent_name=agent_name),
            steps=_STEPS,
            warnings=warnings,
        )
