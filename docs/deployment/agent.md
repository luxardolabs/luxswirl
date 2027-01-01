# LuxSwirl Agent - Docker Deployment Guide

## Overview

The LuxSwirl agent is a lightweight monitoring agent that executes health checks and reports results to the LuxSwirl server. This guide covers deploying the agent using Docker and Docker Compose.

## Prerequisites

- Docker Engine 20.10+ or Docker Desktop
- Docker Compose 2.24+ (optional, but recommended)
- Network access to LuxSwirl server (HTTPS required for external servers)
- A server certificate this machine trusts ([why](../guides/nginx-ssl.md#agents-and-a-private-certificate))
- Registration key from server (`LUXSWIRL_AUTH_KEY`)

## Quick Start

For a whole new site, from its agent to its checks and alerts, see [Add a second site](../guides/second-site.md).

### 1. Create compose.yml

The published agent image is `ghcr.io/luxardolabs/luxswirl-agent` (tagged `:<version>`). To build it from source, run `make build` at the repo root. Compose v2 does not use a `version:` key. A running server gives this file with its own address filled in: `GET /api/v1/admin/agents/install`, or `get_agent_install` for an AI assistant.

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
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
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"

      # Required: registration key from the server
      # (Settings → Registration Keys). The container will not start without it.
      LUXSWIRL_AUTH_KEY: "your-registration-key-here"

      # Optional: agent id (defaults to <hostname>-agent)
      # LUXSWIRL_AGENT_ID: "prod-web-01"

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
```

### 2. Get a Registration Key

The agent authenticates with a registration key. Bring up the **server** first, log in (complete the first-run `/setup` wizard), then go to **Settings → Registration Keys → Create Key** and copy the value into the agent's `LUXSWIRL_AUTH_KEY`. The agent will not start without it.

### 3. Start the Agent

```bash
docker compose up -d
```

The agent checks the server's certificate. With the self-signed one `setup.sh` makes, or a private authority's, see [Agents and a private certificate](../guides/nginx-ssl.md#agents-and-a-private-certificate).

### 4. Approve the Agent and Set Its Tags

The agent registers as **pending**. An admin approves it on the **Agents** page. Tags the agent declares in its config are stored only while it is pending, as a suggestion shown at approval. From approval on, tags are admin-managed: only an admin changes them (the agent's **Edit** panel), and the agent's own heartbeat never does. Tags decide which replicate and distribute checks the agent runs, so an agent cannot widen its own assignments.

### 5. Check Logs

```bash
docker compose logs -f luxswirl_agent
```

The agent connects to the server using `LUXSWIRL_AUTH_KEY`, then fetches its assigned checks from `GET /api/v1/agent/checks?agent_id=<agent-id>`. Once it appears **Online** on the server's **Agents** page, it is connected.

### 5. Add Checks

In the server's web UI:

1. Navigate to agent detail page
1. Click **Add Check**
1. Configure check type (HTTP, TCP, Ping, etc.)
1. Save

## Deployment Scenarios

### Scenario 1: Host Networking (Recommended)

**Best for:** Production, when agent needs to monitor local services

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent
    network_mode: host
    restart: unless-stopped

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data
```

**Advantages:**

- ✅ Can monitor services on host network (`localhost:80`)
- ✅ No port mapping needed

**Disadvantages:**

- ⚠️ Agent uses host's network namespace
- ⚠️ Potential port conflicts with host services

### Scenario 2: Bridge Networking

**Best for:** Development, isolated environments

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent_prod
    restart: unless-stopped

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data

    # No network_mode specified = bridge (default)
```

**Advantages:**

- ✅ Network isolation from host
- ✅ No conflicts with host services
- ✅ Can use custom Docker networks

**Disadvantages:**

- ⚠️ Cannot monitor `localhost` services on host

### Scenario 3: Monitoring Docker Containers

**Best for:** Monitoring other containers, Docker health checks

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent
    network_mode: host
    restart: unless-stopped

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data
      - /var/run/docker.sock:/var/run/docker.sock:ro  # Read-only Docker socket

    # Optional: Security
    user: "1000:999"  # Run as non-root with docker group
```

**Check Configuration (in server UI):**

- Check Type: `http`
- Target: `http://container_name:8080/health` (if on same Docker network)
- Or use service discovery for dynamic containers

### Scenario 4: Multi-Agent Deployment

**Best for:** Monitoring multiple hosts/environments from single Docker host

```yaml
services:
  luxswirl_agent_web:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent_web
    network_mode: bridge
    restart: unless-stopped

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "registration-key-web"
      LUXSWIRL_AGENT_ID: "web-cluster-01"

    volumes:
      - agent_web_data:/app/data

  luxswirl_agent_db:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent_db
    network_mode: bridge
    restart: unless-stopped

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "registration-key-db"
      LUXSWIRL_AGENT_ID: "db-cluster-01"

    volumes:
      - agent_db_data:/app/data

volumes:
  agent_web_data:
  agent_db_data:
```

## Configuration Reference

### Environment Variables

| Variable                                 | Required | Default                       | Description                                                                    |
| ---------------------------------------- | -------- | ----------------------------- | ------------------------------------------------------------------------------ |
| `LUXSWIRL_SERVER_URL`                    | **Yes**  | `http://luxswirl_server:9000` | The server's address, with no path (HTTPS for external servers)                |
| `LUXSWIRL_AUTH_KEY`                      | **Yes**  | -                             | Registration key from server (agent will not start without it)                 |
| `LUXSWIRL_AGENT_ID`                      | No       | `<hostname>-agent`            | Agent id / display name                                                        |
| `LUXSWIRL_IP_ADDRESS`                    | No       | where its requests come from  | IP address the server shows for the agent                                      |
| `LOG__LEVEL`                             | No       | `INFO`                        | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`)                            |
| `LOG_LEVEL`                              | No       | -                             | The same, read when `LOG__LEVEL` is not set, empty or misspelt                 |
| `LOG_FORMAT`                             | No       | `json`                        | `text` for plain log lines                                                     |
| `LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION` | No       | `false`                       | Disable credential encryption (testing only)                                   |
| `LUXSWIRL_ALLOW_INSECURE_HTTP`           | No       | `false`                       | Allow HTTP for external servers (testing only)                                 |
| `LUXSWIRL_ALLOW_SECRETS_OVER_HTTP`       | No       | `false`                       | Take [secrets](../user-guide/secrets.md) from a server reached over plain HTTP |
| `LUXSWIRL_EMERGENCY_WEBHOOK_URL`         | No       | -                             | [Told of failures](../user-guide/emergency-alerts.md) while the server is away |
| `LUXSWIRL_EMERGENCY_CHECKS`              | No       | -                             | The checks it is told of, by name                                              |
| `LUXSWIRL_EMERGENCY_WEBHOOK_SECRET`      | No       | -                             | Signs what is sent there                                                       |

### Volume Mounts

| Path                   | Purpose                       | Required                       |
| ---------------------- | ----------------------------- | ------------------------------ |
| `/app/data`            | Credentials and their key     | **Yes**                        |
| `/app/reports`         | Pending reports, checks cache | **Yes** with `read_only: true` |
| `/var/run/docker.sock` | Docker container monitoring   | Optional                       |
| Custom config files    | Future use                    | Optional                       |

### Networking Requirements

**Outbound (Agent → Server):**

- Port: Server port (default 9000)
- Protocol: HTTPS (or HTTP for internal networks)
- Firewall: Allow outbound to server IP/hostname

**Inbound:**

- None required (agent initiates all connections)

## Health Checks

### Docker Health Check (Built-in)

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent
    network_mode: host
    restart: unless-stopped

    healthcheck:
      test: ["CMD", "python", "-c", "import sys; sys.exit(0)"]  # Basic Python check
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 10s

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data
```

### Monitor Agent Health

```bash
# Check container status
docker ps -f name=luxswirl_agent

# Check health status
docker inspect luxswirl_agent --format='{{.State.Health.Status}}'

# View logs
docker logs luxswirl_agent --tail 100 -f

# Check if agent is reporting
# (View in server UI /agents page)
```

## Logging

### View Logs

```bash
# Follow logs
docker compose logs -f luxswirl_agent

# Last 100 lines
docker logs luxswirl_agent --tail 100

# Since timestamp
docker logs luxswirl_agent --since 2024-01-01T00:00:00

# Export logs
docker logs luxswirl_agent > agent.log
```

### Log Levels

```yaml
environment:
  LOG__LEVEL: "DEBUG"  # Verbose output
  # LOG__LEVEL: "INFO"   # Default
  # LOG__LEVEL: "WARNING"  # Warnings and errors only
  # LOG__LEVEL: "ERROR"    # Errors only
```

A level that cannot be read never stops the agent: `LOG_LEVEL` is used in its place, else `INFO`. With this repository's `compose.yml`, either name in `.env` reaches the server and the bundled agent alike.

### Log Rotation (Docker)

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent
    network_mode: host
    restart: unless-stopped

    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data
```

## Updates and Maintenance

### Updating to New Version

An agent and its server run the same release. Update the server, then every agent in the same sitting. The agent that comes with the server is updated with it, by `./setup.sh`. The agent believes a refusal (a 401 or 403) only when the server marks it as its own (header `X-LuxSwirl-Refused`); a server from before that header marks nothing, so an agent newer than its server treats every refusal as temporary and never recovers a regenerated key or replaces a revoked one by itself. See [Refusals the agent believes](../user-guide/agents.md#refusals-the-agent-believes).

```bash
# Pull latest image
docker compose pull luxswirl_agent

# Recreate container with new image
docker compose up -d luxswirl_agent

# Verify update
docker compose logs luxswirl_agent | head -20
```

**Note:** Credentials persist across updates while the `/app/data` volume does.

### Backup and Restore

**Backup credentials:**

The data volume holds the credentials and the key they are encrypted under (`agent_encryption.key`): back them up together, since one is useless without the other. Without a backup the agent can still register again.

```bash
docker compose run --rm -T --no-deps --entrypoint tar luxswirl_agent -czf - -C /app/data . > agent-credentials-backup.tar.gz
```

**Restore credentials:**

```bash
docker compose stop luxswirl_agent
docker compose run --rm -T --no-deps --entrypoint tar luxswirl_agent -xzf - -C /app/data < agent-credentials-backup.tar.gz
docker compose up -d luxswirl_agent
```

**Note:** A restored volume works on any host: the key travels with it (see [Agent Credential Encryption](../architecture/security-credentials.md)). Keep its backups as private as the credentials.

### Reset Agent (Force Re-registration)

```bash
# Stop agent
docker compose stop luxswirl_agent

# Remove credentials and their key
docker compose run --rm --no-deps --entrypoint rm luxswirl_agent -f /app/data/agent_credentials.json /app/data/agent_encryption.key

# Start agent (will re-register)
docker compose up -d luxswirl_agent

# Approve in server UI
```

## Troubleshooting

### Agent Not Starting

**Check logs:**

```bash
docker compose logs luxswirl_agent
```

**Common issues:**

- ❌ Invalid `LUXSWIRL_SERVER_URL` (typo, wrong port)
- ❌ Invalid `LUXSWIRL_AUTH_KEY` (expired, typo)
- ❌ Network connectivity (firewall, DNS)
- ❌ Certificate errors (self-signed certs)

**Solutions:**

```bash
# Test connectivity
docker exec luxswirl_agent curl -v https://server.example.com:9000/health

# Check environment
docker exec luxswirl_agent env | grep SWIRL

# Restart with fresh credentials
docker compose stop luxswirl_agent
docker compose run --rm --no-deps --entrypoint rm luxswirl_agent -f /app/data/agent_credentials.json /app/data/agent_encryption.key
docker compose up -d luxswirl_agent
```

### Agent Not Reporting

**Symptoms:**

- Agent shows "Offline" in server UI
- No check results appearing

**Diagnosis:**

```bash
# Check agent logs for errors
docker logs luxswirl_agent --tail 50

# Check network from container
docker exec luxswirl_agent curl https://server.example.com:9000/health

# Verify agent is running
docker ps | grep luxswirl_agent
```

**Common causes:**

- Network issues (firewall, routing)
- Server down or unreachable
- API key revoked/invalid
- Agent crashed (check logs)

### Credentials Failed to Decrypt

**Error message** (the agent exits):

```
The credentials file /app/data/agent_credentials.json cannot be decrypted with the agent's encryption key file /app/data/agent_encryption.key
```

or that the key file `cannot be read` / `does not hold a valid key`.

**Cause:**

- The key file was lost, damaged or replaced (a data volume restored only in part)
- The credentials file came from another install

**Solution:** restore `agent_encryption.key` from the backup the credentials came from and restart. Without one, start the install over and approve its new registration:

```bash
docker compose stop luxswirl_agent
docker compose run --rm --no-deps --entrypoint rm luxswirl_agent -f /app/data/agent_credentials.json /app/data/agent_encryption.key
docker compose up -d luxswirl_agent
```

See [Agent Credential Encryption](../architecture/security-credentials.md) for details.

### Agent Registered Before Recovery Secrets Re-registers

**Symptom:** after upgrading, an agent that had not yet received its agent key logs `No recovery secret stored ... registering again; approve the new agent`, and a new pending agent appears in the server UI.

**Cause:** key recovery (`POST /api/v1/agent/{agent_id}/recover-key`) now needs the agent's own recovery secret as well as the registration key. The secret is issued at registration, so an agent registered before this version has none, and the server has no digest to check it against: such an agent can never recover a key.

**Solution:** approve the new registration in the server UI and delete the old, superseded agent. An agent that already holds its agent key keeps running on it; it only needs to register again if it ever loses that key (for example after deleting its credentials), and then it is approved like a new agent.

A recovery refused for a wrong or missing secret answers 401 and is logged on the server as `SECURITY AUDIT: Agent key recovery refused`.

### High CPU/Memory Usage

**Check resource usage:**

```bash
docker stats luxswirl_agent
```

**Common causes:**

- Too many checks configured (>100)
- High check frequency (interval \<10s)
- Large response bodies (JSON checks)
- Memory leak (report bug)

**Solutions:**

- Reduce check count per agent
- Increase check intervals
- Deploy multiple agents
- Update to latest version

### Port Conflicts (Host Mode)

**Error:**

```
Error starting userland proxy: listen tcp 0.0.0.0:9000: bind: address already in use
```

**Solution:** Switch to bridge mode if host network causes conflicts:

```yaml
services:
  luxswirl_agent:
    # Remove network_mode: host
    container_name: luxswirl_agent  # Keep fixed name
```

## Production Best Practices

### 1. Use Host Networking

```yaml
network_mode: host
```

- Best credential stability
- Survives container rebuilds
- Can monitor localhost services

### 2. Set Restart Policy

```yaml
restart: unless-stopped
```

- Agent auto-restarts on failure
- Survives host reboots
- Manual stops respected

### 3. Configure Logging

```yaml
logging:
  driver: "json-file"
  options:
    max-size: "10m"
    max-file: "3"
```

- Prevents disk fill
- Keeps recent logs
- Integrates with log aggregation

### 4. Use Persistent Volumes

```yaml
volumes:
  - agent_data:/app/data
```

- Credentials survive container removal
- Named volumes easier to manage
- Backup-friendly

### 5. Monitor Agent Health

- Set up server alerts for agent offline
- Monitor agent resource usage
- Review agent logs periodically
- Keep agent updated

### 6. Secure Docker Socket (If Used)

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock:ro  # Read-only
```

- Always mount read-only
- Consider rootless Docker; the shipped `compose.yml` then needs the override in installation.md, "Rootless Docker and Podman"
- Audit container access

### 7. Keep the Registration Key out of the Image

Pass `LUXSWIRL_AUTH_KEY` from an environment file you do not commit, or from your orchestrator's secret store, rather than writing it into the compose file. Name each variable the agent gets in `environment:`, read by interpolation, and never load a server's environment file into the agent (`env_file:`): that file holds the server's field-encryption key, session secret and database password, and a synthetic check's script can read its own process environment.

```yaml
# docker compose --env-file .env.agent up -d   (.env.agent holds only agent values)
services:
  luxswirl_agent:
    environment:
      LUXSWIRL_SERVER_URL: ${LUXSWIRL_SERVER_URL}
      LUXSWIRL_AUTH_KEY: ${LUXSWIRL_AUTH_KEY}
```

### 8. Container Hardening and Resource Limits

Run the agent with no capabilities, a read-only root filesystem and a memory and process ceiling, as the Quick Start file does. [SECURITY.md, "Recommended deployment hardening"](../../SECURITY.md#recommended-deployment-hardening) explains each setting. Each synthetic check running at once takes about 200 MB and 80 processes (Chromium), so `4g` and `4096` hold about 15; 200 concurrent pings need about 110 MB. Raise both for an agent that runs more synthetic checks at once: past the memory limit, Chromium is OOM-killed and those checks fail.

## Advanced Configuration

### Custom DNS Servers

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent

    dns:
      - 8.8.8.8
      - 8.8.4.4

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"
```

### Custom Network

```yaml
networks:
  monitoring:
    driver: bridge

services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent

    networks:
      - monitoring

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"
```

### Multiple Servers (Failover)

Not currently supported. Agents connect to single server URL.

**Workaround:** Use load balancer in front of servers:

```yaml
environment:
  LUXSWIRL_SERVER_URL: "https://server-lb.example.com:9000"
```

## The first process, and the process limit

The image starts the agent under `tini` (its entrypoint), which clears the processes a browser leaves as it ends and hands a stop on to the agent. It works the same with `init: true` or `docker run --init`, which are not needed. Two ways of starting the image go round it, and each browser run then leaves dead processes behind:

- `--entrypoint` or compose's `entrypoint:` set to `python`. Give a command instead (`command:`, or the arguments after the image name).
- Kubernetes' `command:`, which replaces the entrypoint. Use `args:`.

`pids_limit` counts every process and thread of the container. A synthetic check takes about 80 while it runs. When the container holds 80% of its limit, the agent logs one warning, `The agent's container nears its process limit`, with both figures. At the limit, a check that needs a process fails with `The agent could not start a process`, which says nothing about its target. Raise `pids_limit` (`AGENT_PIDS_LIMIT` with the shipped `compose.yml`), or run fewer synthetic checks at once.

## Docker Swarm

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2

    deploy:
      mode: global  # One agent per node
      restart_policy:
        condition: on-failure
        delay: 5s
        max_attempts: 3

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data

volumes:
  agent_data:
```

## Migration from Uptime Kuma

LuxSwirl is compatible with Uptime Kuma check configurations:

1. **Export checks** from Uptime Kuma
1. **Import** them on the **Agents** page (the agent card's **Import / Export** button)
1. **Deploy agent** with Docker Compose
1. **Approve agent** in server
1. **Verify checks** running

## Related Documentation

- [Agent Credential Encryption](../architecture/security-credentials.md)
- [Check Types Reference](../user-guide/checks.md)
- [Troubleshooting Guide](../guides/troubleshooting.md)
- [Security Policy](../../SECURITY.md)
- The agent protocol is documented at `/docs` on a running server (Swagger UI, outside production)

## Support

For deployment issues:

1. Check logs: `docker logs luxswirl_agent`
1. Review this guide and troubleshooting section
1. Check server connectivity: `curl https://server.example.com:9000/health`
1. Search existing issues: https://github.com/luxardolabs/luxswirl/issues
1. Open new issue with logs and your compose file (redact secrets)

______________________________________________________________________

**Maintainer:** Luxardo Labs
