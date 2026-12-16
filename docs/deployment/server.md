# LuxSwirl Server - Docker Deployment Guide

## Overview

The LuxSwirl server is a FastAPI application that receives check results from agents, stores them in TimescaleDB, and provides a web UI for monitoring and management. This guide covers deploying the server using Docker and Docker Compose.

## Architecture

```
┌─────────────┐
│   Agents    │───┐
│ (Multiple)  │   │
└─────────────┘   │
                  │ HTTPS (9000)
┌─────────────┐   │
│   Agents    │───┼──────► ┌──────────────┐      ┌──────────────┐
│ (Multiple)  │   │        │  Server   │◄────►│ TimescaleDB  │
└─────────────┘   │        │  (FastAPI)   │      │ (PostgreSQL) │
                  │        └──────────────┘      └──────────────┘
┌─────────────┐   │               │
│   Browser   │───┘               │
│   (Web UI)  │                   │
└─────────────┘                   ▼
                          ┌──────────────┐
                          │  Prometheus  │
                          │  (Scrape)    │
                          └──────────────┘
```

## Prerequisites

- Docker Engine 20.10+ or Docker Desktop
- Docker Compose 2.0+
- 2GB+ RAM (4GB recommended)
- 10GB+ disk space (for TimescaleDB)
- SSL certificate (for production)
- Ports 9000 and 5432 available

## Quick Start

### 1. Create compose.yml

The published server image is `ghcr.io/luxardolabs/luxswirl-backend` (tagged `:<version>`). To build it from source instead, run `make build` at the repo root. Compose v2 does not use a `version:` key.

```yaml
services:
  timescaledb:
    image: timescale/timescaledb:latest-pg16
    container_name: luxswirl_timescaledb
    restart: unless-stopped

    # PostgreSQL uses /dev/shm for parallel query workers, sort buffers, and
    # hash joins. Docker's default is 64MB — too small for any non-trivial
    # query (you'll see `could not resize shared memory segment` in the server
    # logs when it happens). 1GB is a conservative floor.
    shm_size: '1gb'

    environment:
      POSTGRES_DB: luxswirl
      POSTGRES_USER: luxswirl
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}

    volumes:
      - timescale_data:/var/lib/postgresql/data

    expose:
      - "5432"   # Internal only

    healthcheck:
      test: ["CMD-SHELL", "PGPASSWORD=$$POSTGRES_PASSWORD psql -h 127.0.0.1 -U $$POSTGRES_USER -d $$POSTGRES_DB -tAc 'select 1' >/dev/null"]
      interval: 10s
      timeout: 5s
      retries: 5

  luxswirl_server:
    image: ghcr.io/luxardolabs/luxswirl-backend:2026.11.0
    container_name: luxswirl_server
    restart: unless-stopped

    # The image starts the server alone. Migrations run once per release, before
    # it starts: `docker compose run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head`.

    depends_on:
      timescaledb:
        condition: service_healthy

    environment:
      # Database — a single connection URL (SQLAlchemy/asyncpg DSN). Keep the
      # password in sync with POSTGRES_PASSWORD above.
      DATABASE__URL: postgresql+asyncpg://luxswirl:${POSTGRES_PASSWORD}@timescaledb:5432/luxswirl

      # Server settings
      SERVER__ENVIRONMENT: production

      # Trusted hosts (REQUIRED) — public hostname + the agent's in-network name
      ALLOWED_HOSTS: your-domain.com,luxswirl_server

      # CORS (REQUIRED in production) — the exact URL users type in the browser
      SERVER__CORS_ORIGINS: '["https://your-domain.com:9000"]'
      SERVER__CORS_CREDENTIALS: "true"

      # Security (REQUIRED, a Fernet key; generate once and keep it)
      SECURITY__FIELD_ENCRYPTION_KEY: ${FIELD_ENCRYPTION_KEY}

      # Logging
      LOG__LEVEL: INFO

    ports:
      - "9000:9000"

    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9000/health"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 30s

volumes:
  timescale_data:
    driver: local
```

> `POSTGRES_PASSWORD` and `FIELD_ENCRYPTION_KEY` are read from a `.env` file (or the shell). The server refuses to start without `SECURITY__FIELD_ENCRYPTION_KEY`; see [.env File](#env-file-production-secrets) for how to generate it. Keep the field-encryption key: a new one cannot read the check credentials stored under the old one. A server that generated its own key keeps it in its data directory (`data/server/field_encryption_key` beside the compose file, or `/app/data` on its volume): set the setting from that file, never a new value. The server, and `alembic upgrade`, refuse to run under a key that cannot read every stored encrypted value, and name each row it cannot read (see [Troubleshooting](../guides/troubleshooting.md#server-refuses-to-start-encrypted-values-do-not-decrypt)).

### 2. Start Services

```bash
# Start in background
docker compose --profile nginx up -d

# View logs
docker compose logs -f
```

> Migrations run before the server starts, once per release: `docker compose --env-file .env.prod run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head`. In the upstream repo, `make prod-deploy` sends compose.yml and the env file to the prod node, migrates, recreates the stack and checks the live version.

### 3. Access Web UI

Navigate to: `http://localhost:9000`

**First login:**

There are **no default credentials**. On first launch the app redirects you to a setup page to create the admin account:

1. Copy the one-time setup token the server printed in its log (`docker compose logs luxswirl_server | grep setup`).
1. Open the URL above — you'll be redirected to **`/setup`**.
1. Paste the token, choose an admin **username** and **password**, submit, then sign in. (Accounts are username + password only — no email.)

**Unattended / automation (optional):** set `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` in your `.env` before first boot; the admin is created on that boot and a password change is forced at first sign-in. **Locked out:** `docker compose exec luxswirl_server python -m app.cli reset-password <username>`. See [First admin and recovery](../reference/settings-reference.md#first-admin-and-recovery).

### 4. Create Registration Key

1. Login to web UI
1. Navigate to **Settings → Registration Keys**
1. Click **Create Key**
1. Copy key for agent deployment

### 5. Configure First Agent

Use the registration key from step 4 in agent's `LUXSWIRL_AUTH_KEY` environment variable.

See [Agent Docker Deployment](agent.md) for details.

## Environment Variables Reference

### Database Configuration

The database is configured with a **single** connection URL — there are no separate host/port/name/user/password variables. `POSTGRES_PASSWORD` is consumed by the TimescaleDB container and is typically interpolated into `DATABASE__URL`.

| Variable                 | Required | Default       | Description                                                                               |
| ------------------------ | -------- | ------------- | ----------------------------------------------------------------------------------------- |
| `DATABASE__URL`          | **Yes**  | local default | SQLAlchemy/asyncpg DSN, e.g. `postgresql+asyncpg://luxswirl:PW@timescaledb:5432/luxswirl` |
| `DATABASE__ECHO`         | No       | `false`       | Log SQL queries (debug)                                                                   |
| `DATABASE__POOL_SIZE`    | No       | `20`          | Connection pool size                                                                      |
| `DATABASE__MAX_OVERFLOW` | No       | `10`          | Max overflow connections                                                                  |
| `POSTGRES_PASSWORD`      | **Yes**  | -             | Password for the TimescaleDB container (sync with `DATABASE__URL`)                        |

### Server Settings

| Variable              | Required | Default       | Description                                          |
| --------------------- | -------- | ------------- | ---------------------------------------------------- |
| `SERVER__HOST`        | No       | `0.0.0.0`     | Listen address                                       |
| `SERVER__PORT`        | No       | `9000`        | Listen port                                          |
| `SERVER__ENVIRONMENT` | No       | `development` | Environment (`development`, `staging`, `production`) |

### CORS Configuration

| Variable                   | Required  | Default | Description                |
| -------------------------- | --------- | ------- | -------------------------- |
| `SERVER__CORS_ORIGINS`     | **Yes**\* | `[]`    | Allowed origins JSON array |
| `SERVER__CORS_CREDENTIALS` | No        | `true`  | Allow credentials          |

\* Required in production mode

`ALLOWED_HOSTS` is required in every mode: see [Trusted hosts](../reference/settings-reference.md#trusted-hosts-allowed_hosts).

**Example:**

```yaml
SERVER__CORS_ORIGINS: '["https://server.example.com:9000", "https://monitoring.example.com"]'
```

### Security Settings

| Variable                         | Required | Default | Description                                                                                                 |
| -------------------------------- | -------- | ------- | ----------------------------------------------------------------------------------------------------------- |
| `SECURITY__FIELD_ENCRYPTION_KEY` | Yes      | None    | Fernet key for encrypting sensitive DB fields; keep it, since a new key cannot read what the old one stored |

### Logging Configuration

| Variable             | Required | Default    | Description                                                 |
| -------------------- | -------- | ---------- | ----------------------------------------------------------- |
| `LOG__LEVEL`         | No       | `INFO`     | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) |
| `LOG__MODULE_LEVELS` | No       | (defaults) | Per-module log levels (JSON)                                |

**Example:**

```yaml
LOG__MODULE_LEVELS: '{"luxswirl.services.check": "WARNING", "sqlalchemy": "WARNING"}'
```

## Production Deployment

### Complete compose.yml for Production

(Compose v2 — no `version:` key. The upstream repo ships one `compose.yml`; the environment is `.env.prod`. Migrate, then start it: `docker compose --env-file .env.prod run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head`, then `docker compose --env-file .env.prod --profile nginx up -d`.)

```yaml
services:
  timescaledb:
    image: timescale/timescaledb:latest-pg16
    container_name: luxswirl_timescaledb
    restart: unless-stopped
    shm_size: '1gb'

    environment:
      POSTGRES_DB: luxswirl
      POSTGRES_USER: luxswirl
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}  # Use .env file

    volumes:
      - timescale_data:/var/lib/postgresql/data

    # Only expose to internal network
    networks:
      - luxswirl_internal

    # Remove port exposure for security
    # ports:
    #   - "5432:5432"

    healthcheck:
      test: ["CMD-SHELL", "PGPASSWORD=$$POSTGRES_PASSWORD psql -h 127.0.0.1 -U $$POSTGRES_USER -d $$POSTGRES_DB -tAc 'select 1' >/dev/null"]
      interval: 10s
      timeout: 5s
      retries: 5

    # Resource limits
    deploy:
      resources:
        limits:
          cpus: '2.0'
          memory: 2G
        reservations:
          cpus: '0.5'
          memory: 512M

  luxswirl_server:
    image: ghcr.io/luxardolabs/luxswirl-backend:2026.11.0
    container_name: luxswirl_server
    restart: unless-stopped

    # The image starts the server alone. Migrations run once per release, before
    # it starts: `docker compose run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head`.

    depends_on:
      timescaledb:
        condition: service_healthy

    environment:
      # Database — single DSN (sync the password with POSTGRES_PASSWORD)
      DATABASE__URL: postgresql+asyncpg://luxswirl:${POSTGRES_PASSWORD}@timescaledb:5432/luxswirl

      # Server
      SERVER__ENVIRONMENT: production

      # Trusted hosts (REQUIRED)
      ALLOWED_HOSTS: monitoring.yourdomain.com,luxswirl_server

      # CORS (YOUR DOMAIN!)
      SERVER__CORS_ORIGINS: '["https://monitoring.yourdomain.com:9000"]'
      SERVER__CORS_CREDENTIALS: "true"

      # Security (REQUIRED, a Fernet key; generate once and keep it)
      SECURITY__FIELD_ENCRYPTION_KEY: ${FIELD_ENCRYPTION_KEY}

      # Logging
      LOG__LEVEL: INFO

    ports:
      - "9000:9000"

    networks:
      - luxswirl_internal
      - luxswirl_external

    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9000/health"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 30s

    # Resource limits
    deploy:
      resources:
        limits:
          cpus: '1.0'
          memory: 1G
        reservations:
          cpus: '0.25'
          memory: 256M

    # Log rotation
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"

  # Optional: Nginx reverse proxy for SSL termination
  nginx:
    image: nginx:alpine
    container_name: luxswirl_nginx
    restart: unless-stopped

    ports:
      - "443:443"
      - "80:80"

    volumes:
      - ./nginx.conf:/etc/nginx/nginx.conf:ro
      - ./ssl:/etc/nginx/ssl:ro

    networks:
      - luxswirl_external

    depends_on:
      - luxswirl_server

volumes:
  timescale_data:
    driver: local

networks:
  luxswirl_internal:
    driver: bridge
  luxswirl_external:
    driver: bridge
```

### .env File (Production Secrets)

```bash
# .env - DO NOT COMMIT TO GIT!

# Database password (used by the timescaledb container + DATABASE__URL)
POSTGRES_PASSWORD=your_secure_db_password_here

# Required: the field-encryption key. Generate it once and keep it:
#   python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
FIELD_ENCRYPTION_KEY=your_generated_fernet_key_here
```

### SSL/TLS Setup with Nginx

**nginx.conf:**

```nginx
events {
    worker_connections 1024;
}

http {
    upstream luxswirl_server {
        server luxswirl_server:9000;
    }

    # Redirect HTTP to HTTPS
    server {
        listen 80;
        server_name monitoring.yourdomain.com;
        return 301 https://$server_name$request_uri;
    }

    # HTTPS server
    server {
        listen 443 ssl http2;
        server_name monitoring.yourdomain.com;

        # SSL certificates
        ssl_certificate /etc/nginx/ssl/fullchain.pem;
        ssl_certificate_key /etc/nginx/ssl/privkey.pem;

        # SSL security settings
        ssl_protocols TLSv1.2 TLSv1.3;
        ssl_ciphers HIGH:!aNULL:!MD5;
        ssl_prefer_server_ciphers on;

        # Security headers
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
        add_header X-Frame-Options "SAMEORIGIN" always;
        add_header X-Content-Type-Options "nosniff" always;

        # Proxy settings
        location / {
            proxy_pass http://luxswirl_server;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;

            # WebSocket support (if needed)
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
        }

        # Increase timeouts for long-running requests
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
        proxy_read_timeout 60s;
    }
}
```

**Trusted proxy configuration (required for accurate rate limiting and audit logs):**

The server reads the client's address from `X-Forwarded-For` only when the request comes from a trusted proxy. Without one it would see every client as the proxy, so they would share one rate-limit bucket and audit logs would record the proxy's address for every event.

By default it trusts loopback and the addresses the name `nginx` resolves to, the proxy the shipped compose file runs, looked up again every 30 seconds:

```yaml
# compose.yml — luxswirl_server service environment:
environment:
  # Defaults shown; set these only if your proxy is not the compose service `nginx`.
  SECURITY__TRUSTED_PROXY_HOSTS: '["nginx"]'
  SECURITY__TRUSTED_PROXY_NETWORKS: '["127.0.0.0/8","::1/128"]'
```

For a proxy with another name, list it in `SECURITY__TRUSTED_PROXY_HOSTS`; for one at a fixed address (e.g., AWS ALB on a known subnet), add that range to `SECURITY__TRUSTED_PROXY_NETWORKS`. If LuxSwirl is exposed directly with no proxy in front, set both to `[]`, so `X-Forwarded-For` is ignored entirely. See `docs/reference/settings-reference.md` for full details.

**Directory structure:**

```
.
├── compose.yml
├── .env
├── nginx.conf
└── ssl/
    ├── fullchain.pem
    └── privkey.pem
```

## Database Management

### Initial Setup

Before the server first starts, the one-off migration (`alembic upgrade head`, above) builds the schema; the server's start then sets up TimescaleDB itself: hypertables, continuous aggregates, compression, and retention.

The admin account is created through the token-gated `/setup` page on first launch (or from `INITIAL_ADMIN_USERNAME`/`INITIAL_ADMIN_PASSWORD` on an empty install, for unattended installs) — there is **no** default admin user.

### Database Backup

**Automated backup script:**

```bash
#!/bin/bash
# backup-server-db.sh

BACKUP_DIR="/backups/luxswirl"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="$BACKUP_DIR/luxswirl_backup_$TIMESTAMP.sql"

mkdir -p $BACKUP_DIR

# Backup database
docker exec luxswirl_timescaledb pg_dump -U luxswirl luxswirl > $BACKUP_FILE

# Compress
gzip $BACKUP_FILE

# Keep last 7 days
find $BACKUP_DIR -name "luxswirl_backup_*.sql.gz" -mtime +7 -delete

echo "Backup completed: ${BACKUP_FILE}.gz"
```

**Schedule with cron:**

```bash
# Run daily at 2 AM
0 2 * * * /path/to/backup-server-db.sh
```

### Database Restore

```bash
# Stop server
docker compose stop luxswirl_server

# Restore database
gunzip -c luxswirl_backup_20250111_020000.sql.gz | \
  docker exec -i luxswirl_timescaledb psql -U luxswirl luxswirl

# Start server
docker compose start luxswirl_server
```

### Database Maintenance

**Check database size:**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  SELECT pg_size_pretty(pg_database_size('luxswirl')) AS size;
"
```

**Check TimescaleDB hypertables:**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  SELECT * FROM timescaledb_information.hypertables;
"
```

**Check retention policies:**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  SELECT * FROM timescaledb_information.jobs WHERE proc_name = 'policy_retention';
"
```

**Manually compress chunks (optional):**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  SELECT compress_chunk(c) FROM show_chunks('check_results') c;
"
```

## User Management

### Change Your Password

1. Log in, then open **Profile** (top right)
1. Click **Change Password**
1. Enter your current password and a new one that meets the password policy (by default at least 8 characters with an uppercase letter, a lowercase letter and a digit; an admin sets it under **Settings → System Defaults → Security → Password Complexity**)
1. Save

### Create Additional Users

**Via Web UI:**

1. Login as admin
1. Navigate to **Settings → Users**
1. Click **Create User**
1. Fill in details (username, role)
1. Set a temporary password
1. Send credentials to user (they must change on first login)

**Roles:**

- `admin` - Full system access
- `editor` - Manage checks and agents
- `viewer` - Read-only access

### Reset Forgotten Password

```bash
# Access database
docker exec -it luxswirl_timescaledb psql -U luxswirl luxswirl

# Update password (hashed automatically by application)
# For now, reset admin password to 'admin':
UPDATE users SET password_hash = '$2b$12$...' WHERE username = 'admin';

# Or use Python to generate bcrypt hash
docker exec -it luxswirl_server python -c "
from passlib.context import CryptContext
pwd_context = CryptContext(schemes=['bcrypt'], deprecated='auto')
print(pwd_context.hash('new_password_here'))
"
```

## Monitoring and Health Checks

### Health Endpoints

**Server health:**

```bash
curl http://localhost:9000/health
# Response: {"status":"healthy","version":"1.0.0","commit":"<build commit>","environment":"production"}
```

**Database connectivity:**

```bash
# Via web UI: Settings → Database Health
# Shows connection status, table counts, disk usage
```

### Prometheus Metrics

**Metrics endpoint:**

```
http://localhost:9000/metrics
```

**Available metrics:**

- `luxswirl_check_success` - Check success/failure (0/1)
- `luxswirl_check_up` - Check still reporting (0/1)
- `luxswirl_check_latency_seconds` - Check latency
- `luxswirl_check_last_execution_time` - Last execution timestamp
- `luxswirl_agent_up` - Agent online status (0/1)

**Prometheus configuration:**

```yaml
# prometheus.yml
scrape_configs:
  - job_name: 'luxswirl_server'
    static_configs:
      - targets: ['server.example.com:9000']
    metrics_path: '/metrics'
    scheme: https
```

### Grafana Dashboard

Import dashboard JSON (coming soon) or create custom:

**Example queries:**

```promql
# Check success ratio (luxswirl_check_success is a 1/0 gauge per check)
avg(luxswirl_check_success)

# Agent count
count(luxswirl_agent_up == 1)

# Check latency (95th percentile)
histogram_quantile(0.95, rate(luxswirl_check_latency_seconds_bucket[5m]))
```

## Logging

### View Logs

```bash
# Server logs
docker compose logs -f luxswirl_server

# Database logs
docker compose logs -f timescaledb

# Last 100 lines
docker compose logs --tail 100 server

# Since timestamp
docker compose logs --since 2024-01-01T00:00:00 server
```

### Log Levels

**Change log level (restart required):**

```yaml
environment:
  LOG__LEVEL: DEBUG
```

**Per-module logging:**

```yaml
environment:
  LOG__MODULE_LEVELS: '{
    "luxswirl.server": "DEBUG",
    "luxswirl.services": "INFO",
    "sqlalchemy": "WARNING",
    "uvicorn": "INFO"
  }'
```

### External Log Aggregation

**Syslog driver:**

```yaml
services:
  luxswirl_server:
    logging:
      driver: syslog
      options:
        syslog-address: "tcp://syslog.example.com:514"
        tag: "luxswirl_server"
```

**Fluentd/Loki:**

```yaml
services:
  luxswirl_server:
    logging:
      driver: fluentd
      options:
        fluentd-address: "localhost:24224"
        tag: "luxswirl.server"
```

## Updates and Maintenance

### Update Server

```bash
# Pull latest images
docker compose pull

# Recreate containers
docker compose --profile nginx up -d

# Verify update
docker compose logs luxswirl_server | head -20

# Check version
curl http://localhost:9000/health | jq '.version'
```

### Database Migration

Migrations run once per release, before the server starts on the new image. The server never migrates itself: it refuses to start on a database its migrations have not reached, naming the command.

**Migrate:**

```bash
docker compose --env-file .env.prod run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head
```

### Rollback

**Server rollback:**

```bash
# Pin a specific version tag in your compose file, then:
docker compose --profile nginx down
docker pull ghcr.io/luxardolabs/luxswirl-backend:1.0.5
docker compose --profile nginx up -d
```

**Database rollback:**

```bash
# Restore from backup
docker compose stop luxswirl_server
docker exec -i luxswirl_timescaledb psql -U luxswirl luxswirl < backup.sql
docker compose start luxswirl_server
```

## Troubleshooting

### Server Won't Start

**Check logs:**

```bash
docker compose logs luxswirl_server
```

**Common issues:**

1. **Database connection failed:**

   ```
   ERROR: could not connect to server
   ```

   - Verify `DATABASE__URL` (host, port, credentials, db name)
   - Check database is running: `docker compose ps timescaledb`
   - Check database health: `docker compose exec timescaledb pg_isready`

1. **CORS configuration error:**

   ```
   ValueError: CORS origins not configured for production
   ```

   - Set `SERVER__CORS_ORIGINS` in production mode
   - Use JSON array format: `'["https://domain.com"]'`

1. **Port already in use:**

   ```
   Error starting userland proxy: listen tcp 0.0.0.0:9000: bind: address already in use
   ```

   - Check what's using port: `lsof -i :9000`
   - Change port: `SERVER__PORT: 9001`

### Agents Not Connecting

**Symptoms:**

- Agents show "Registration failed"
- 401/403 errors in agent logs

**Diagnosis:**

```bash
# Test from agent host
curl -v https://server.example.com:9000/health

# Check server logs for incoming requests
docker compose logs luxswirl_server | grep "POST /api/v1/agent/reports"

# Verify registration key
# Settings → Registration Keys in web UI
```

**Solutions:**

- Check firewall rules (allow inbound 9000)
- Verify SSL certificate (self-signed certs need agent config)
- Check CORS settings
- Verify registration key is active

### High CPU/Memory Usage

**Check resource usage:**

```bash
docker stats luxswirl_server luxswirl_timescaledb
```

**Common causes:**

- Too many agents (>100)
- High check frequency (thousands of checks/min)
- Large database (>100GB)
- Inefficient queries (check slow query log)

**Solutions:**

- Enable compression: See database maintenance
- Adjust retention: Default 90 days
- Add more CPU/RAM: Update your compose file
- Tune PostgreSQL: See database tuning guide

### Database Performance Issues

**Check database size:**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  SELECT pg_size_pretty(pg_database_size('luxswirl'));
"
```

**Check slow queries:**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  SELECT pid, query, query_start, state
  FROM pg_stat_activity
  WHERE state != 'idle'
  ORDER BY query_start;
"
```

**Enable compression (recommended):**

```bash
docker exec luxswirl_timescaledb psql -U luxswirl luxswirl -c "
  ALTER TABLE check_results SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'check_id',
    timescaledb.compress_orderby = 'timestamp DESC'
  );

  SELECT add_compression_policy('check_results', INTERVAL '7 days');
"
```

### Web UI Not Loading

**Symptoms:**

- Blank page
- CSS/JS not loading
- 404 errors

**Check:**

```bash
# Verify static files mounted correctly
docker exec luxswirl_server ls /app/web/static/

# Check nginx configuration (if using)
docker exec luxswirl_nginx nginx -t

# Browser developer console for errors
# F12 → Console tab
```

**Solutions:**

- Clear browser cache (Ctrl+Shift+R)
- Check CORS settings
- Verify reverse proxy configuration
- Check server logs for errors

## Production Best Practices

### 1. Use SSL/TLS

- ✅ Use Nginx/Caddy for SSL termination
- ✅ Use Let's Encrypt for free certificates
- ✅ Enforce HTTPS redirect
- ✅ Enable HSTS headers

### 2. Secure Database

- ✅ Do NOT expose port 5432 externally
- ✅ Use strong passwords (16+ chars)
- ✅ Use internal Docker network
- ✅ Enable connection encryption (SSL)

### 3. Configure CORS Properly

```yaml
# Specific domains only (NOT '*')
SERVER__CORS_ORIGINS: '["https://monitoring.yourdomain.com:9000"]'
```

### 4. Enable Security Features

```yaml
# Required; the server refuses to start without it.
SECURITY__FIELD_ENCRYPTION_KEY: "<fernet-key>"
```

### 5. Set Resource Limits

```yaml
deploy:
  resources:
    limits:
      cpus: '2.0'
      memory: 2G
```

### 6. Configure Log Rotation

```yaml
logging:
  driver: "json-file"
  options:
    max-size: "10m"
    max-file: "3"
```

### 7. Automated Backups

- Daily database backups
- Retain 7-30 days
- Test restore procedure
- Store off-site

### 8. Monitoring

- Monitor server health endpoint
- Alert on database issues
- Track resource usage
- Monitor agent connectivity

### 9. Update Strategy

- Test updates in staging
- Backup before updating
- Schedule maintenance windows
- Have rollback plan

### 10. Documentation

- Document your deployment
- Keep secrets in .env (not git)
- Document custom configurations
- Maintain runbooks

## Scaling Considerations

### Vertical Scaling (Single Instance)

**Server:**

- 2 CPU cores → ~50 agents, ~500 checks
- 4 CPU cores → ~150 agents, ~1500 checks
- 8 CPU cores → ~300 agents, ~3000 checks

**Database:**

- 2GB RAM → ~100K results/day
- 4GB RAM → ~500K results/day
- 8GB RAM → ~1M+ results/day

### Horizontal Scaling (Future)

Not currently supported:

- Multiple server instances
- Load balancer
- Database read replicas
- Redis for session storage

## Related Documentation

- [Agent Docker Deployment](agent.md)
- [Agent Credential Encryption](../architecture/security-credentials.md)
- [Check Types Reference](../user-guide/checks.md)
- [Security Policy](../../SECURITY.md)
- The agent protocol is documented at `/docs` on a running server (Swagger UI, outside production)

## Support

For server deployment issues:

1. Check logs: `docker compose logs luxswirl_server`
1. Review troubleshooting section
1. Check database connectivity and health
1. Search existing issues: https://github.com/luxardolabs/luxswirl/issues
1. Open new issue with logs and configuration (redact secrets)

______________________________________________________________________

**Maintainer:** Luxardo Labs
