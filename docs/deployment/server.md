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
- Docker Compose 2.24+
- 2GB+ RAM (4GB recommended)
- 10GB+ disk space (for TimescaleDB)
- SSL certificate (for production)
- Port 9000 available (or another: `./setup.sh --port`)

## Install

`./setup.sh <domain>` installs and starts the server: see the [Installation guide](installation.md). This page is the reference for what it set up.

To create the first admin unattended, set `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` in `.env` before the first run: the admin is created then, and changes the password at first sign-in. See [First admin and recovery](../reference/settings-reference.md#first-admin-and-recovery).

## Environment Variables Reference

### Database Configuration

`setup.sh` writes two connection URLs. `DATABASE__URL` is the database's superuser, `luxswirl`, whose password is `POSTGRES_PASSWORD`: it is used to make the server's own role and hand it LuxSwirl's tables, before each release's migrations. `DATABASE__APP_URL` is that role, `luxswirl_app`: the migrations and the server sign in as it, and the server's container is given neither the superuser's address nor its password. See [The server's database role](#the-servers-database-role).

| Variable                 | Required | Default       | Description                                                                                                                                      |
| ------------------------ | -------- | ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `DATABASE__URL`          | **Yes**  | local default | The database's superuser, e.g. `postgresql+asyncpg://luxswirl:PW@timescaledb:5432/luxswirl`                                                      |
| `DATABASE__APP_URL`      | No       | -             | The server's own role, e.g. `postgresql+asyncpg://luxswirl_app:PW2@timescaledb:5432/luxswirl`. Without it the server signs in at `DATABASE__URL` |
| `DATABASE__TLS`          | No       | `false`       | `true` for [a database on another machine](#a-database-on-another-machine): encrypted, and its certificate verified                              |
| `DATABASE__TLS_CA_FILE`  | No       | -             | The authority that signed that certificate, a PEM file in the server's container                                                                 |
| `DATABASE__ECHO`         | No       | `false`       | Log SQL queries (debug)                                                                                                                          |
| `DATABASE__POOL_SIZE`    | No       | `20`          | Connection pool size                                                                                                                             |
| `DATABASE__MAX_OVERFLOW` | No       | `10`          | Max overflow connections                                                                                                                         |
| `POSTGRES_PASSWORD`      | **Yes**  | -             | Password for the TimescaleDB container (sync with `DATABASE__URL`)                                                                               |

**A TimescaleDB container started without `compose.yml`** needs 1 GB of shared memory. PostgreSQL sorts and joins in `/dev/shm`, which Docker limits to 64 MB by default, and past that a query fails with `could not resize shared memory segment`. `compose.yml` sets it. With `docker run`, add `--shm-size=1g`; on Kubernetes, mount a memory volume there:

```yaml
    volumeMounts:
      - { name: dshm, mountPath: /dev/shm }
volumes:
  - name: dshm
    emptyDir: { medium: Memory, sizeLimit: 1Gi }
```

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

`LOG_LEVEL` and `LOG_MODULE_LEVELS` work too: `LOG__LEVEL` wins over `LOG_LEVEL`, and `LOG_MODULE_LEVELS` is applied over `LOG__MODULE_LEVELS`, or over its defaults when that is not set. A `LOG__LEVEL` that is empty or misspelt is passed over for `LOG_LEVEL`, and that one for `INFO`. In `LOG_MODULE_LEVELS` a level that is none, `OFF` included, means `INFO`: use `CRITICAL` to quieten a logger ([what else it does with a bad value](../reference/settings-reference.md#logging-log__)). At `ERROR` the log leaves out the setup token that a first start prints; `docker compose exec luxswirl_server sh -c 'cat /tmp/admin-setup-token; echo'` shows it.

**Example:**

```yaml
LOG__MODULE_LEVELS: '{"luxswirl.services.check": "WARNING", "sqlalchemy": "WARNING"}'
```

The server writes no line for each request: the nginx in front keeps the access log. `"uvicorn.access": "INFO"` turns the server's own on. It writes each request's path and query as they were sent.

## Trusted Proxies

The server reads the client's address from `X-Forwarded-For` only when the request comes from a trusted proxy. Without one it would see every client as the proxy, so they would share one rate-limit bucket and audit logs would record the proxy's address for every event.

**With `compose.yml`** that proxy is the stack's own nginx, and there is nothing to set. `setup.sh` gives nginx a fixed address, `FRONT_NGINX_ADDRESS` in `.env`, and the server is started believing that address alone (`FORWARDED_ALLOW_IPS`). For a proxy of your own in front of nginx, see [Behind Your Own Proxy](../guides/nginx-ssl.md#behind-your-own-proxy).

**Without it**, give the server your proxy's exact address in the environment it starts with:

```bash
FORWARDED_ALLOW_IPS=10.0.0.5        # default: 127.0.0.1, a proxy on the same host
```

Two settings cover a proxy whose address is not known in advance, `SECURITY__TRUSTED_PROXY_HOSTS` (names, looked up every 30 seconds) and `SECURITY__TRUSTED_PROXY_NETWORKS` (ranges): [Trusted Proxy Networks](../reference/settings-reference.md#trusted-proxy-networks--what-this-controls).

**Without `compose.yml`, always set `SECURITY__TRUSTED_PROXY_HOSTS`**: to the proxy's fully qualified name, or to `[]` where none is needed. Its default is the bare name `nginx`, which a resolver with search domains (Kubernetes, many company networks) completes, so a host named `nginx` in a searched domain would be believed about every client's address.

## Database Management

### Initial Setup

`setup.sh` builds the schema with a one-off migration (`alembic upgrade head`) before the server starts; the server's start then sets up TimescaleDB itself: hypertables, continuous aggregates, compression, and retention.

The admin account is created through the token-gated `/setup` page on first launch (or from `INITIAL_ADMIN_USERNAME`/`INITIAL_ADMIN_PASSWORD` on an empty install, for unattended installs) — there is **no** default admin user.

### Backup and Restore

`./backup.sh` and `./backup.sh restore`: see [Backup and Disaster Recovery](installation.md#backup-and-disaster-recovery).

### Database Maintenance

The server vacuums its tables and refreshes its aggregates by itself, as jobs on the Scheduler page: [Maintenance jobs](../user-guide/database-health.md#maintenance-jobs).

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

An admin resets anyone's under **Settings → Users**. When no admin can sign in:

```bash
docker compose exec luxswirl_server python -m app.cli reset-password <username>
```

## Monitoring and Health Checks

### Health Endpoints

**Server health:**

```bash
curl https://luxswirl.example.com:9000/health
# Response: {"status":"healthy","version":"1.0.0","commit":"<build commit>","environment":"production"}
```

**Ready to work** (`200` while the database answers, `503` while it does not): watch this one from outside, since `/health` answers whenever the process runs.

```bash
curl -f https://luxswirl.example.com:9000/health/ready
```

**Database connectivity:**

```bash
# Via web UI: Settings → Database Health
# Shows connection status, table counts, disk usage
```

### Prometheus Metrics

**Metrics endpoint:**

```
https://luxswirl.example.com:9000/metrics
```

**Available metrics:**

- `luxswirl_check_success` - Check success/failure (0/1)
- `luxswirl_check_up` - Check still reporting (0/1)
- `luxswirl_check_degraded` - Check passed slower than its own `latency_warn_ms` (0/1); no series for a check with no such limit
- `luxswirl_check_latency_seconds` - Check latency
- `luxswirl_heartbeat_run_seconds` - How long the last run of a [heartbeat](../user-guide/heartbeats.md)'s job took; no series for a job that never says when it starts
- `luxswirl_check_last_execution_time` - Last execution timestamp
- `luxswirl_agent_up` - Agent online status (0/1)
- `luxswirl_database_pool_*` - How full the server's pool of database connections is: [what each says, and an alert rule](../user-guide/settings.md#when-the-database-connections-run-out)

A series is exported while the agent it names runs the check it names: it goes at the next scrape once the agent or the check is deleted or renamed, or the check no longer runs on that agent. A figure an agent sends as null (the query latency of a query that failed) is not exported.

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

### OpenTelemetry

The server and the agents send traces, and the server the same metrics, to a collector: [OpenTelemetry](../user-guide/opentelemetry.md).

### Grafana Dashboard

Queries for a dashboard over the scraped metrics:

```promql
# Check success ratio (luxswirl_check_success is a 1/0 gauge per check)
avg(luxswirl_check_success)

# Agent count
count(luxswirl_agent_up == 1)

# Each check's latency, 95th percentile over the last hour (luxswirl_check_latency_seconds is a gauge)
quantile_over_time(0.95, luxswirl_check_latency_seconds[1h])
```

## Logging

### View Logs

```bash
# Server logs
docker compose logs -f luxswirl_server

# Database logs
docker compose logs -f timescaledb

# Last 100 lines
docker compose logs --tail 100 luxswirl_server

# Since timestamp
docker compose logs --since 2026-01-01T00:00:00 luxswirl_server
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

`git checkout main && git pull && ./setup.sh`, and roll back, as [Upgrading](installation.md#upgrading) and [Rollback](installation.md#rollback) say.

**An install set up by hand, with `.env.prod`**, keeps working as it is. `.env.prod` names the network nginx reaches the server on, once: a range no other network on the machine has (`docker network inspect $(docker network ls -q) | grep Subnet` lists those), and nginx's address in it.

```bash
FRONT_SUBNET=172.28.51.0/24
FRONT_IP_RANGE=172.28.51.128/25
FRONT_NGINX_ADDRESS=172.28.51.10
```

```bash
umask 077                       # the dump holds every stored credential
docker compose --env-file .env.prod exec -T timescaledb pg_dump -U luxswirl -Fc luxswirl > before-upgrade.dump
git pull
COMPOSE_ENV_FILES=.env.prod ./database.sh move               # from 2027.01.1 or earlier: PostgreSQL 16 to 18
docker compose --env-file .env.prod --profile nginx down     # the database volume stays
sed -i 's/^TAG=.*/TAG='"$(cat VERSION)"'/' .env.prod
docker compose --env-file .env.prod pull
docker compose --env-file .env.prod run --rm luxswirl_migrate
docker compose --env-file .env.prod --profile nginx up -d
```

**To roll it back** to the release before, do as [Rollback](installation.md#rollback), A, says, with `.env.prod` in place of `.env`, and `--env-file .env.prod` after each `docker compose`. To 2026.12.1, keeping what was recorded since, undo the newer release's database changes while `.env.prod` still names it:

```bash
docker compose --env-file .env.prod stop luxswirl_server luxswirl_agent
docker compose --env-file .env.prod run --rm --no-deps luxswirl_server alembic -c /app/alembic.ini downgrade 4e8b1d7c2a90
git checkout v2026.12.1
sed -i 's/^TAG=.*/TAG=2026.12.1/' .env.prod
docker compose --env-file .env.prod --profile nginx up -d
docker compose --env-file .env.prod restart nginx     # it looks the server's address up once, at its start
```

2026.12.1 runs on PostgreSQL 16, so from 2027.01.2 on this needs the `compose.override.yml` of [Going back to a release on PostgreSQL 16](installation.md#going-back-to-a-release-on-postgresql-16) beside it before the `up`. Without it, 2026.12.1 starts on the database as it was before the move.

To go back to `before-upgrade.dump` instead, restore it by [TimescaleDB's procedure](https://docs.timescale.com/self-hosted/latest/backup-and-restore/logical-backup/) in place of the `downgrade`.

**To hand it to `setup.sh`** and use the shorter commands from then on:

```bash
docker compose --env-file .env.prod --profile nginx down     # the database volume stays
grep -v '^ENV=' .env.prod > .env && chmod 600 .env
chmod 600 .env.prod && mv .env.prod env.prod.old
./setup.sh <the name people open>
```

### Database Migration

`setup.sh` applies a release's migrations before it starts the server. The server never migrates itself: it refuses to start on a database its migrations have not reached, and names the command:

```bash
docker compose run --rm luxswirl_migrate
```

Each migration is a transaction of its own, run while the release before still answers. One that finds a table in use gives way to the requests and tries again, for up to 5 minutes, and a second run started meanwhile waits as long for the first, and says that it waits. A run that did no migration at all (the encryption key is not this database's, another run went on for longer) says so and ends with exit status 3: the version that runs is not affected. An upgrade of a database that a newer release migrated ends with 6, and changes nothing there either. Any other failure (a setting that is refused, a container that did not start, a run that was killed, a database that went away just as a migration was committed) leaves that open: see whether the server still runs (`docker compose ps`), correct what the output names and run it again, which does what is left. If a migration fails after others were done, which ends with exit status 4, those before it stay: correct what it names and run the same command, or `setup.sh`, again, and it goes on from there. Do not leave it there: until it is done, the older server runs on a database it does not wholly know, and may not start on it again. To give the upgrade up instead, restore the backup `setup.sh` made before it began.

#### Results stored before TimescaleDB

The tables of results belong to TimescaleDB, and a start of the server converts them while they are empty. In a database that got the extension late they hold results already. Until they are converted the dashboard fails, and each start logs `check_results_hourly is missing`. `./setup.sh` converts them, with all they hold, after the migrations, also when the version stays the same. Without it, run the migration command (`docker compose run --rm luxswirl_migrate`, or `python -m alembic upgrade head` in `apps/backend` without Docker), then restart the server. `make prod-deploy` does it as it migrates.

- **Results wait meanwhile.** A million results take about a minute, and five million took just over three on the machine it was measured on. Until then LuxSwirl stores nothing and most pages do not load. The agents keep their results and send them afterwards. A job that calls a [heartbeat](../user-guide/heartbeats.md) address is answered with an error, and has to call again.
- **It needs room** on the database's disk for a second copy of the table, for as long as it takes.
- **Cut off, it changes nothing.** The table is as it was within seconds, the server that runs goes on with it, and the next run starts from the beginning. So does one that found a table in use for 5 minutes, which ends with the table's name.

A database a newer release migrated is another matter: the older server says `Database is ahead of this build` and goes on, but a column it reads may be gone (a release before 2027.01.0 ends there with `column job_configurations.average_duration does not exist`), and its own `alembic upgrade head`, and so `setup.sh`, stops at `Can't locate revision`. `./backup.sh restore` goes on past that, with a warning. How to go back: [Rollback](installation.md#rollback).

### TimescaleDB's version

The database's image (`timescale/timescaledb:latest-pg18`) brings newer versions of TimescaleDB, and a database keeps the one it was made with until it is updated. An older one goes on running on a newer image, but its policies can fail there: old results may then stay, uncompressed, until the disk is full, and the hourly and daily figures may fall behind. So the database of `compose.yml` updates itself: each time it starts, before anything can connect, it brings TimescaleDB to its image's version. A newer image arrives with `./setup.sh`, a deploy, or `docker compose pull && docker compose up -d`. An update takes seconds.

- **`./setup.sh`** makes a backup first when the newer image has another TimescaleDB. If the update fails, nothing is changed, LuxSwirl goes on running on the older one, and setup says why.

- **A pull or a deploy without `setup.sh`** makes no backup: run `./backup.sh` before it (with `.env.prod`, the `pg_dump` of "Update Server", above). If the update fails, the database starts as it was, and LuxSwirl on it; `docker compose logs timescaledb` says `TimescaleDB could not be updated` and why, and each later start tries again ([what to do](../guides/troubleshooting.md#timescaledb-could-not-be-updated)). The [Alerting page](../user-guide/alerting.md) and [Database Health](../user-guide/database-health.md#policies-that-fail) tell of policies that keep failing.

- **A database of your own, and an install without Docker:** LuxSwirl never updates TimescaleDB there, and starts whatever its version. After you installed a newer TimescaleDB package and restarted PostgreSQL, make a backup, stop the server and the agent, and run this as a superuser. `-X` matters: it has to be the first statement of its session.

```bash
psql -X -d luxswirl -c 'ALTER EXTENSION timescaledb UPDATE'
```

A backup made under an older TimescaleDB can be restored: `./backup.sh restore` and `./volume.sh restore` put it back as it was and then update it. An `entrypoint:` that a `compose.override.yml` gives `timescaledb` takes the place of the update.

After an update the policies that failed run again within about five minutes, and by themselves from then on. Whatever they left undone is done at that run: every result older than the retention setting is deleted, and all that is older than the compression setting is compressed.

### The server's database role

The server's role owns LuxSwirl's tables, so it does all that the server does: migrations, TimescaleDB's policies, `VACUUM`, the retention settings and the [statement figures](../user-guide/database-health.md#slowest-statements). It is no superuser: a statement smuggled into the server runs no program and reads no file on the database's machine, and touches no other database or role there. A role of that name that exists already is taken over: it gets the password in `DATABASE__APP_URL`, loses the rights to make roles and databases and every membership in another role, and has no end (`VALID UNTIL`). One that is a superuser is refused.

`./setup.sh` makes it, on a new install and in an upgrade. It leaves an address of your own alone:

- **`DATABASE__URL` names a database or a role of your own.** Nothing changes, and the server signs in there. To have a role made there too, let `DATABASE__URL` name a superuser and add `DATABASE__APP_URL`, the same address with another role and password. `./setup.sh`, or `luxswirl_migrate`, makes it before the migrations. A hosted PostgreSQL that gives you no superuser needs no second role.
- **An address the server is given in `compose.override.yml`**, under `environment:` of `luxswirl_server`, stays the server's, and `./setup.sh` migrates that database, with the hosts, networks, volumes and keys the override gives the server. No role is made there. An address in an `env_file:` there is passed over for `.env`'s: `./setup.sh` stops before it changes anything and asks you to move the line to `environment:`. Without `setup.sh`, `luxswirl_migrate` has only what the override gives `luxswirl_migrate` itself. Migrate in the server's container instead:

```bash
FRONT_SERVER_ADDRESS='' docker compose run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head
```

- **An install set up by hand, with `.env.prod`**, goes on as the superuser until `.env.prod` has the line. Add it before the `luxswirl_migrate` step of the upgrade:

```bash
echo "DATABASE__APP_URL=postgresql+asyncpg://luxswirl_app:$(openssl rand -hex 24)@timescaledb:5432/luxswirl" >> .env.prod
```

Keep the line from then on. Without it the server still works, but it is a superuser again, on tables that its former role could have changed: the role protects nothing until the line is back. Put the same line back, and run the `luxswirl_migrate` step and the start of the upgrade again.

To change the role's password, change it in `DATABASE__APP_URL` and run `./setup.sh`. A tool of your own that reads the database as `luxswirl` goes on working.

### A database on another machine

The database of `compose.yml` shares a private network with the server, and needs no TLS. One on another machine does: without it, anybody on the way can read LuxSwirl's login and all it stores, or answer in the database's place. In `.env`:

```bash
DATABASE__URL=postgresql+asyncpg://luxswirl:PW@db.example.com:5432/luxswirl
DATABASE__TLS=true
DATABASE__TLS_CA_FILE=/app/database-ca.pem      # leave it out for a certificate of a public authority
```

Every connection is then encrypted, the migrations' too, and the certificate has to be signed by that authority, in date, and for the name in the address. A server that offers no TLS, or fails any of these, is refused before the login is sent. With a file of your own, that authority alone counts. Give it to the server's container in a `compose.override.yml` beside `compose.yml`, readable for everybody (`chmod 644`), then run `./setup.sh`:

```yaml
services:
  luxswirl_server:
    volumes:
      - ./database-ca.pem:/app/database-ca.pem:ro
```

Without `setup.sh`, `luxswirl_migrate` needs the same `volumes:`.

- **`DATABASE__TLS` comes before the address.** An address that asks for less (`?ssl=disable`) is held to it all the same.
- **Without it, the address decides**, as before. `?ssl=require` encrypts and verifies nothing, so another server can still take the database's place. An address that says nothing uses TLS where the server offers it, and plain text where it does not. The server never refuses either, and warns once at its start: `The connection to the database leaves this container for another host`. A database in another container of the same machine gets that line too, and needs nothing.
- **It holds for each of the server's addresses**, `DATABASE__APP_URL` too. The database of `compose.yml` offers no TLS: leave the setting out for that one.
- **It needs TimescaleDB**, the Community edition (the Apache one has no continuous aggregates). As a superuser, in LuxSwirl's database: `CREATE EXTENSION IF NOT EXISTS timescaledb;`. Without it the server starts and stores results, but the dashboard and every uptime figure fail, and the log says `check_results_hourly is missing`. Create it then, and run `./setup.sh`, which [converts the results stored so far](#results-stored-before-timescaledb) and starts the server again.
- **Its PostgreSQL is yours.** It may stay on 16: `./database.sh move` is for the database of `compose.yml`, and refuses. That one still runs beside LuxSwirl, unused, and `setup.sh` [moves it to PostgreSQL 18](installation.md#from-postgresql-16-to-18).
- **Back it up where it is.** `backup.sh` and `volume.sh` are for the database of `compose.yml`. With another, `backup.sh` refuses, and `setup.sh` upgrades without a backup and says so. To dump it as strictly from a machine with PostgreSQL's tools:

```bash
pg_dump -Fc "host=db.example.com user=luxswirl dbname=luxswirl sslmode=verify-full sslrootcert=database-ca.pem" > luxswirl.dump
```

### Memory limits

A container past its limit is stopped by the kernel and starts again, and the rest of the machine goes on. Each limit is a line in `.env`; change it, then run `./setup.sh`.

| Setting            | For                            | Default                                                                                  |
| ------------------ | ------------------------------ | ---------------------------------------------------------------------------------------- |
| `DB_MEM_LIMIT`     | The database                   | Three quarters of this machine's memory, written by `setup.sh`. Without `setup.sh`: none |
| `SERVER_MEM_LIMIT` | The server, and its migrations | `4g`, or three quarters of this machine's memory where that is less (`setup.sh`)         |
| `NGINX_MEM_LIMIT`  | nginx                          | `512m`                                                                                   |
| `AGENT_MEM_LIMIT`  | The agent                      | `4g` ([SECURITY.md](../../SECURITY.md#recommended-deployment-hardening))                 |

`0` is no limit. What each was measured to take, with 10,000 checks and 8 million results:

| What                                                                                       | Memory |
| ------------------------------------------------------------------------------------------ | ------ |
| Server, at rest                                                                            | 220 MB |
| Server, an import of 10,000 checks                                                         | 430 MB |
| Server, 20 readers of the whole fleet's health at once                                     | 1.3 GB |
| Server, a report of 5,000 results with 60 KB of details each                               | 1.8 GB |
| Migrations, from 2026.12.1                                                                 | 140 MB |
| Database made for 4 GB: a dump, an index, `VACUUM FULL`, 40 queries at once, a compression | 1.6 GB |
| nginx, 8,000 open connections                                                              | 300 MB |

**Give the database a share of the machine, never a small fixed number.** At its first start TimescaleDB sets PostgreSQL up for the memory it sees (a quarter of it is `shared_buffers`), and writes that down. A limit that comes later does not change it: a database with the settings of a 56 GB machine takes 14 GB for its buffers alone, and under a limit of `4g` it was killed at an ordinary `INSERT`. Three quarters leaves room for all that PostgreSQL gives itself. The [move to PostgreSQL 18](installation.md#from-postgresql-16-to-18) sets the new database up for the limit it finds, and takes along what you set by hand. To go lower, lower its own settings first, and restart it:

```bash
docker compose exec timescaledb psql -U luxswirl -c "ALTER SYSTEM SET shared_buffers = '1GB'" -c "ALTER SYSTEM SET maintenance_work_mem = '256MB'"
docker compose restart timescaledb
```

`setup.sh` leaves a limit that is there as it is. After the machine got more memory or less, or `.env` moved to another one, take `DB_MEM_LIMIT` and `SERVER_MEM_LIMIT` out of `.env` and run `./setup.sh`: it writes them anew. When a limit is hit: [Out of memory](../guides/troubleshooting.md#a-container-runs-out-of-memory).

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

   - Verify `DATABASE__APP_URL`, or `DATABASE__URL` where there is none (host, port, credentials, db name)
   - `password authentication failed for user "luxswirl_app"`: the database has no such role yet, or another password for it. Run `./setup.sh`, which sets both right
   - Check database is running: `docker compose ps timescaledb`
   - Check database health: `docker compose exec timescaledb pg_isready -h 127.0.0.1` (over the network: as the database starts it answers on its socket first, and ends once more)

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

- Compress sooner: [Database Defaults](../user-guide/settings.md#database-defaults)
- Adjust retention: Default 90 days
- Raise a limit that is hit: [Memory limits](#memory-limits)
- [Tune PostgreSQL](installation.md#postgresql-tuning)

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
# The stylesheet, from the server itself
docker compose exec luxswirl_server ls app/static/css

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
