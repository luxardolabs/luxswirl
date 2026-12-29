"""The compose file that starts an agent on a machine of its own.

It is kept here alone: `docs/deployment/agent.md` shows it with the example address and
this release's tag (`tests/agents/test_agent_install.py` holds the two together), and the
admin API and MCP give it with a server's own address. It never holds a registration key,
only the place for one: whoever reads an answer is not who may join an agent.
"""

import json

from app.shared.secret_reference import Origin
from app.shared.url_security import validate_server_url

AGENT_IMAGE = "ghcr.io/luxardolabs/luxswirl-agent"
KEY_VARIABLE = "LUXSWIRL_AUTH_KEY"
KEY_PLACEHOLDER = "your-registration-key-here"
# The address the guide shows, and no install's own.
EXAMPLE_SERVER = "https://server.example.com:9000"

_NAME = """\
      # Optional: agent id (defaults to <hostname>-agent)
      # LUXSWIRL_AGENT_ID: "prod-web-01"
"""

_COMPOSE = """\
services:
  luxswirl_agent:
    image: {image}
    container_name: luxswirl_agent
    command: ["python", "-m", "app.main"]
    network_mode: host  # Recommended for stability
    restart: unless-stopped

    # Container hardening: see SECURITY.md, "Recommended deployment hardening"
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    read_only: true
    tmpfs:
      - /tmp
      - /app/logs:uid=1000,gid=1000,mode=0700
    mem_limit: 4g
    pids_limit: 4096

    environment:
      # Required: the server's address, with no path
      # (HTTPS for external servers, HTTP allowed for internal)
      LUXSWIRL_SERVER_URL: {server_url}

      # Required: registration key from the server
      # (Settings → Registration Keys). The container will not start without it.
      {key_variable}: "{key_placeholder}"

{agent_name}
      # Optional: logging level
      # LOG__LEVEL: "INFO"

      # Optional: a collector this machine reaches, for the agent's traces
      # OTEL_EXPORTER_OTLP_ENDPOINT: "http://collector.internal:4318"

    volumes:
      # Persistent credential storage
      - agent_data:/app/data
      # Pending reports and the checks cache (survive a recreated container)
      - agent_reports:/app/reports

      # Optional: Docker socket for container checks
      # - /var/run/docker.sock:/var/run/docker.sock:ro

volumes:
  agent_data:
    driver: local
  agent_reports:
    driver: local
"""


def agent_image(version: str) -> str:
    """The agent's image of the server's own release: the two run the same one."""
    return f"{AGENT_IMAGE}:{version}"


def server_address(text: str) -> str:
    """`text` as the server's address an agent takes: a scheme, a host and a port.

    Raises:
        ValueError: It is no such address. The message quotes nothing of it.
    """
    try:
        origin = Origin.parse(text.strip())
    except ValueError:
        origin = None
    # An origin is a database's too, where a check's secret may go.
    if origin is None or origin.scheme not in ("http", "https"):
        raise ValueError(
            "server_url is the server's address alone: http:// or https://, a host and "
            "a port, with no path and no user"
        )
    return str(origin)


def refused_over_http(server_url: str) -> bool:
    """Whether an agent refuses to send its key to `server_url`: plain HTTP to an
    address that is not on a network of its own."""
    try:
        validate_server_url(server_url)
    except ValueError:
        return True
    return False


def _quoted(value: str) -> str:
    """`value` in YAML's double quotes, read by compose as it is written."""
    text = json.dumps(value.replace("$", "$$"), ensure_ascii=False)
    # JSON leaves these as they are, and YAML ends a line at some and refuses others.
    return "".join(c if c.isprintable() else f"\\U{ord(c):08x}" for c in text)


def agent_compose(
    version: str, server_url: str, *, agent_name: str | None = None
) -> str:
    """The compose file for an agent of this release that reports to `server_url`."""
    return _COMPOSE.format(
        image=agent_image(version),
        server_url=_quoted(server_url),
        key_variable=KEY_VARIABLE,
        key_placeholder=KEY_PLACEHOLDER,
        agent_name=(
            f"      LUXSWIRL_AGENT_ID: {_quoted(agent_name)}\n" if agent_name else _NAME
        ),
    )
