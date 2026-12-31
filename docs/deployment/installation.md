# LuxSwirl Installation Guide

**Production-ready deployment guide for self-hosted environments.**

This guide covers installing LuxSwirl on Ubuntu/Debian servers, configuring HTTPS with reverse proxy, database setup, and security hardening.

______________________________________________________________________

## Table of Contents

1. [Prerequisites](#prerequisites)
1. [Architecture Overview](#architecture-overview)
1. [Option 1: Docker Compose (Recommended)](#option-1-docker-compose-recommended)
1. [Option 2: Manual Installation](#option-2-manual-installation)
1. [Reverse Proxy Setup (HTTPS)](#reverse-proxy-setup-https)
1. [Database Configuration](#database-configuration)
1. [Security Hardening](#security-hardening)
1. [Monitoring LuxSwirl Itself](#monitoring-luxswirl-itself)
1. [Backup and Disaster Recovery](#backup-and-disaster-recovery)
1. [Upgrading](#upgrading)
1. [Troubleshooting](#troubleshooting)

______________________________________________________________________

## Prerequisites

### Hardware Requirements

**Minimum** (small deployment, \<500 checks):

- **CPU**: 2 cores
- **RAM**: 4 GB
- **Disk**: 50 GB SSD
- **Network**: 100 Mbps

**Recommended** (medium deployment, 500-2,000 checks):

- **CPU**: 4 cores
- **RAM**: 8 GB
- **Disk**: 200 GB SSD (NVMe preferred)
- **Network**: 1 Gbps

**Large scale** (2,000+ checks):

- **CPU**: 8+ cores
- **RAM**: 16+ GB
- **Disk**: 500 GB NVMe SSD
- **Network**: 1 Gbps
- **Database**: Separate server (dedicated TimescaleDB instance)

### Software Requirements

**Operating System** (tested):

- Ubuntu 22.04 LTS or 24.04 LTS (recommended)
- Debian 12 (Bookworm)
- RHEL 9 / Rocky Linux 9 / AlmaLinux 9
- Docker-compatible Linux kernel 3.10+

**Dependencies**:

- Git, Docker 20.10+ and Docker Compose 2.24+
- OR Python 3.14+ and PostgreSQL 18 with TimescaleDB 2.23+

**Network**:

- Inbound: HTTPS (443), HTTP (80 for redirect)
- Outbound: HTTPS (443) for agent check targets
- Internal: PostgreSQL (5432) if using separate database server

### Domain and SSL

**Production requirements**:

- Domain name (e.g., `luxswirl.example.com`)
- DNS A record pointing to server IP
- SSL certificate (Let's Encrypt recommended, free)

**Optional**:

- Separate domain for status pages (e.g., `status.example.com`)
- Wildcard certificate (e.g., `*.example.com`)

______________________________________________________________________

## Architecture Overview

**Three-component architecture**:

```
┌─────────────────────────────────────────────────────────────┐
│                         Internet                            │
└───────────────────────────┬─────────────────────────────────┘
                            │ HTTPS (443)
                            ▼
                   ┌────────────────┐
                   │  Reverse Proxy │  (nginx, Traefik, Cloudflare)
                   │  SSL Termination│
                   └────────┬───────┘
                            │ HTTP (9000)
                            ▼
                   ┌────────────────┐
                   │   Server    │  FastAPI + Web UI
                   │  (Port 9000)   │  Receives agent reports
                   └────────┬───────┘
                            │
                ┌───────────┴───────────┐
                │                       │
                ▼                       ▼
       ┌────────────────┐      ┌───────────────┐
       │  TimescaleDB   │      │   Agent(s)    │
       │  (Port 5432)   │      │  Check        │
       │  Time-series   │      │  Executors    │
       │  Storage       │      └───────────────┘
       └────────────────┘
```

**Deployment models**:

**Single server** (small scale):

- All components on one machine
- Docker Compose for orchestration
- 50-500 checks, 1-5 agents

**Multi-server** (medium scale):

- Server + database on separate servers
- Agents distributed globally
- 500-5,000 checks, 5-50 agents

**High availability** (large scale):

- Load balancer + multiple servers
- PostgreSQL replication (primary + read replicas)
- Agents distributed across regions
- 5,000+ checks, 50+ agents

______________________________________________________________________

## Option 1: Docker Compose (Recommended)

**Advantages**:

- ✅ Fastest deployment (15-30 minutes)
- ✅ Isolated containers (no dependency conflicts)
- ✅ Easy upgrades (`git pull && ./setup.sh`)
- ✅ Portable across servers

**Disadvantages**:

- ❌ Requires Docker knowledge
- ❌ Less control over system-level tuning

### Step 1: Install Docker

**Ubuntu/Debian**:

```bash
# Update package index
sudo apt update

# Install dependencies
sudo apt install -y apt-transport-https ca-certificates curl software-properties-common

# Add Docker GPG key
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg

# Add Docker repository
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

# Install Docker
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin

# Verify installation
docker --version
docker compose version
```

**RHEL/Rocky/AlmaLinux**:

```bash
# Install Docker
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/rhel/docker-ce.repo
sudo yum install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin

# Start Docker
sudo systemctl start docker
sudo systemctl enable docker

# Verify
docker --version
```

**Add user to docker group** (avoid sudo):

```bash
sudo usermod -aG docker $USER
# Log out and back in for group change to take effect
```

### Step 2: Install LuxSwirl

```bash
cd /opt
sudo git clone https://github.com/luxardolabs/luxswirl.git
cd luxswirl
sudo ./setup.sh luxswirl.example.com
```

Setup writes `.env` with generated secrets, makes a self-signed certificate, prepares the database, starts the server behind nginx, and prints the address and a one-time setup token. It needs nothing on the host but Docker.

| Option                                 | What it does                                                                                            |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `--port 443`                           | Host port, 9000 by default. `127.0.0.1:9443` listens on that address alone                              |
| `--ssl-dir DIR`                        | Uses your `fullchain.pem` and `privkey.pem` in DIR                                                      |
| `--proxy-network NAME --proxy-from IP` | Runs behind a proxy you already have. See [Reverse proxy](../guides/nginx-ssl.md#behind-your-own-proxy) |
| `--name NAME`                          | A second LuxSwirl on this machine, from a clone of its own                                              |
| `--no-start`                           | Writes `.env` and stops, to edit it before the first start                                              |

It needs Docker Compose 2.24 or later. With no domain, LuxSwirl is for this machine alone, at `https://localhost:9000`.

**Keep `.env`, and keep it private.** The database's stored credentials cannot be read without its `SECURITY__FIELD_ENCRYPTION_KEY`. `./backup.sh` includes it.

### Step 3: Create the Admin and Start the Agent

1. Open the printed address. The browser warns once about the self-signed certificate.
1. Create the admin account with the setup token, and sign in.
1. **Settings → Registration Keys → Create Key**, then start the agent that comes with the server:
   ```bash
   sudo ./setup.sh agent <registration key>
   ```
1. Approve it on the **Agents** page.

Agents on other machines: see [the agent guide](agent.md). They check the server's certificate, so give the server [a real one](../guides/nginx-ssl.md#your-own-certificate) first.

### Changing Settings

Give setup the new domain or option, and the rest follows: `sudo ./setup.sh new.example.com`, or `sudo ./setup.sh --port 443`. For any other setting, edit `.env` ([`.env.example`](../../.env.example) lists them all), then run `sudo ./setup.sh`.

Everything else is plain Docker Compose, run in this directory: `docker compose ps`, `docker compose logs -f luxswirl_server`, `docker compose down`.

**Rootless Docker and Podman.** `compose.yml` gives each long-running service (`timescaledb`, `luxswirl_server`, `luxswirl_agent`, `luxswirl_agent_standalone`, `nginx`, `chronocollector`) `oom_score_adj: -500`, so under memory pressure the kernel kills a test or build container before the stack. Lowering a process's OOM score below its parent's needs `CAP_SYS_RESOURCE` in the host's namespace: a container without it is refused the same write (`echo -500 > /proc/self/oom_score_adj` gives `Permission denied`). Rootful Docker sets the value itself. A rootless Docker or Podman daemon runs without that capability, so it can refuse to start those containers or leave the value unset. On a rootless runtime, put a `compose.override.yml` beside `compose.yml` that sets the value back to the default:

```yaml
services:
  timescaledb: { oom_score_adj: 0 }
  luxswirl_server: { oom_score_adj: 0 }
  luxswirl_agent: { oom_score_adj: 0 }
  nginx: { oom_score_adj: 0 }
```

Add the other services the same way if you run them. The stack then runs without the OOM ranking: give the host enough memory that nothing else on it competes with the database.

______________________________________________________________________

## Option 2: Manual Installation

**Advantages**:

- ✅ Full control over system configuration
- ✅ Better integration with system services (systemd)
- ✅ Easier performance tuning

**Disadvantages**:

- ❌ Complex setup (1-2 hours)
- ❌ Manual dependency management
- ❌ More difficult upgrades

### Step 1: Install System Dependencies

**Ubuntu/Debian**:

```bash
# Update package index
sudo apt update && sudo apt upgrade -y

# Install Python 3.14+
sudo apt install -y python3.14 python3.14-venv python3-pip

# Install PostgreSQL 18, from PostgreSQL's own repository
sudo apt install -y postgresql-common
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
sudo apt install -y postgresql-18 postgresql-client-18

# Install TimescaleDB
sudo sh -c "echo 'deb [signed-by=/usr/share/keyrings/timescale.keyring] https://packagecloud.io/timescale/timescaledb/ubuntu/ $(lsb_release -c -s) main' > /etc/apt/sources.list.d/timescaledb.list"
wget --quiet -O - https://packagecloud.io/timescale/timescaledb/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/timescale.keyring
sudo apt update
sudo apt install -y timescaledb-2-postgresql-18

# Tune TimescaleDB (recommended)
sudo timescaledb-tune --quiet --yes

# Restart PostgreSQL
sudo systemctl restart postgresql
```

### Step 2: Create Database and User

```bash
# Switch to postgres user
sudo -u postgres psql

-- Create database and user
CREATE DATABASE luxswirl;
CREATE USER luxswirl WITH ENCRYPTED PASSWORD 'CHANGE_THIS_SECURE_PASSWORD';
GRANT ALL PRIVILEGES ON DATABASE luxswirl TO luxswirl;

-- Connect to luxswirl database
\c luxswirl

-- Enable TimescaleDB extension
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- Count each statement's runs and time, for the Database Health page
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
GRANT EXECUTE ON FUNCTION pg_stat_statements_reset TO luxswirl;
ALTER SYSTEM SET shared_preload_libraries = 'timescaledb', 'pg_stat_statements';

-- Exit psql
\q
```

PostgreSQL loads a library only as it starts:

```bash
sudo systemctl restart postgresql
```

### Step 3: Create LuxSwirl User

```bash
# Create system user for LuxSwirl
sudo useradd -r -s /bin/bash -d /opt/luxswirl -m luxswirl

# Switch to luxswirl user
sudo su - luxswirl
```

### Step 4: Clone Repository and Install Dependencies

```bash
# Clone repository
cd /opt/luxswirl
git clone https://github.com/luxardolabs/luxswirl.git .

# Create virtual environment
python3 -m venv venv
source venv/bin/activate

# Install Python dependencies (Poetry, per component)
pip install --upgrade pip poetry
cd apps/backend && poetry install --only main && cd ../..
cd apps/agent && poetry install --only main && cd ../..
```

### Step 5: Configure Environment

Create `.env` file:

```bash
nano /opt/luxswirl/.env
```

**Production `.env`**:

```env
# Database — single connection URL (SQLAlchemy/asyncpg DSN)
DATABASE__URL=postgresql+asyncpg://luxswirl:CHANGE_THIS_SECURE_PASSWORD@localhost:5432/luxswirl

# Security (REQUIRED; generate as in Step 3 and keep it)
SECURITY__FIELD_ENCRYPTION_KEY=
SERVER__CORS_ORIGINS=["https://luxswirl.example.com"]
# The public hostname, plus localhost: the systemd agent below posts to
# http://localhost:9000.
ALLOWED_HOSTS=luxswirl.example.com,localhost
# No proxy is trusted by name: loopback, where yours connects from, is trusted already.
SECURITY__TRUSTED_PROXY_HOSTS=[]

# Server
SERVER__PORT=9000
SERVER__HOST=127.0.0.1  # Bind to localhost only (reverse proxy handles public)

# Logging
LOG__LEVEL=INFO
```

### Step 6: Initialize Database Schema

```bash
# Apply database migrations: once now, and again after every upgrade, before
# the server starts (the Docker deploy runs the same command in a one-off
# container). Shared code is imported as app.shared: copy apps/shared over each
# component's placeholder package first (the images do the same), and again
# after every upgrade.
cp -r /opt/luxswirl/apps/shared/. /opt/luxswirl/apps/backend/app/shared/
cp -r /opt/luxswirl/apps/shared/. /opt/luxswirl/apps/agent/app/shared/
cd /opt/luxswirl/apps/backend
PYTHONPATH=. python -m alembic upgrade head
```

The `luxswirl` role of Step 2 is no superuser, so this server needs no `DATABASE__APP_URL`. Where yours is one, see [The server's database role](server.md#the-servers-database-role): give the last command both addresses, and it makes the role before it migrates. The server's own `.env` then holds the new role's address alone, as `DATABASE__URL`.

### Step 7: Create systemd Services

**Server service** (`/etc/systemd/system/luxswirl_server.service`):

```ini
[Unit]
Description=LuxSwirl Server
After=network.target postgresql.service
Requires=postgresql.service

[Service]
Type=simple
User=luxswirl
WorkingDirectory=/opt/luxswirl/apps/backend
Environment="PATH=/opt/luxswirl/venv/bin"
Environment="PYTHONPATH=/opt/luxswirl/apps/backend"
EnvironmentFile=/opt/luxswirl/.env
ExecStart=/opt/luxswirl/venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 9000
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
```

**Agent service** (`/etc/systemd/system/luxswirl-agent.service`):

```ini
[Unit]
Description=LuxSwirl Agent
After=network.target luxswirl_server.service
Requires=luxswirl_server.service

[Service]
Type=simple
User=luxswirl
WorkingDirectory=/opt/luxswirl/apps/agent
Environment="PATH=/opt/luxswirl/venv/bin"
Environment="PYTHONPATH=/opt/luxswirl/apps/agent"
EnvironmentFile=/opt/luxswirl/.env
# The server's address, with no path.
Environment="LUXSWIRL_SERVER_URL=http://localhost:9000"
Environment="LUXSWIRL_AGENT_ID=default-agent"
# LUXSWIRL_AUTH_KEY must be set (in .env) — generate it via Settings →
# Registration Keys in the server UI after first login.
ExecStart=/opt/luxswirl/venv/bin/python -m app.main
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
```

### Step 8: Start Services

```bash
# Reload systemd
sudo systemctl daemon-reload

# Enable services (start on boot)
sudo systemctl enable luxswirl_server
sudo systemctl enable luxswirl-agent

# Start services
sudo systemctl start luxswirl_server
sudo systemctl start luxswirl-agent

# Check status
sudo systemctl status luxswirl_server
sudo systemctl status luxswirl-agent

# View logs
sudo journalctl -u luxswirl_server -f
sudo journalctl -u luxswirl-agent -f
```

______________________________________________________________________

## Reverse Proxy Setup (HTTPS)

The Docker Compose install serves HTTPS itself. For your own certificate, or to put it behind a proxy you already run, see [Certificates and reverse proxies](../guides/nginx-ssl.md).

A manual installation has no nginx of its own: point yours at `http://127.0.0.1:9000`, serve HTTPS (sign-in needs it), and send `Host`, `X-Forwarded-For $remote_addr` and `X-Forwarded-Proto https`. The server trusts `X-Forwarded-For` from loopback. Keep `SECURITY__TRUSTED_PROXY_HOSTS=[]` (Step 5): its default trusts whatever host the name `nginx` resolves to, which a search domain could answer ([Trusted Proxies](server.md#trusted-proxies)).

______________________________________________________________________

## Database Configuration

### PostgreSQL Tuning

**Edit PostgreSQL config** (`/etc/postgresql/18/main/postgresql.conf`):

```conf
# Memory settings (adjust based on server RAM)
shared_buffers = 2GB                    # 25% of total RAM
effective_cache_size = 6GB              # 75% of total RAM
maintenance_work_mem = 512MB
work_mem = 50MB

# Checkpoint settings
checkpoint_completion_target = 0.9
wal_buffers = 16MB
default_statistics_target = 100

# Query planner
random_page_cost = 1.1                  # For SSD (default 4.0 is for HDD)
effective_io_concurrency = 200          # For SSD

# Parallel query
max_parallel_workers_per_gather = 2
max_parallel_workers = 4

# Connection settings
max_connections = 200

# Logging
logging_collector = on
log_directory = 'log'
log_filename = 'postgresql-%Y-%m-%d.log'
log_rotation_age = 1d
log_min_duration_statement = 1000       # Log slow queries (>1s)
```

**Restart PostgreSQL**:

```bash
sudo systemctl restart postgresql
```

### TimescaleDB-Specific Configuration

**Enable compression** (via LuxSwirl web UI):

1. Navigate to Settings → Database Health
1. Set "Compress after": 7 days
1. Compression runs automatically (background job)

**Set retention policy** (via LuxSwirl web UI):

1. Settings → Database Health
1. Set "Retention period": 90 days (or 30/60/180/365)
1. Old data deleted automatically

**Manual configuration** (advanced):

```sql
-- Connect to database
sudo -u postgres psql -d luxswirl

-- Enable compression on check_results hypertable
SELECT add_compression_policy('check_results', INTERVAL '7 days');

-- Set retention policy (delete data older than 90 days)
SELECT add_retention_policy('check_results', INTERVAL '90 days');

-- View compression stats
SELECT * FROM timescaledb_information.compressed_chunk_stats;
```

### Database Backups

See [Backup and Disaster Recovery](#backup-and-disaster-recovery).

______________________________________________________________________

## Security Hardening

### 1. Firewall Configuration

**UFW (Ubuntu/Debian)**:

```bash
# Install UFW
sudo apt install -y ufw

# Default policies
sudo ufw default deny incoming
sudo ufw default allow outgoing

# Allow SSH (important: do this first!)
sudo ufw allow 22/tcp

# Allow HTTP/HTTPS
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp

# Enable firewall
sudo ufw enable

# Check status
sudo ufw status verbose
```

### 2. Fail2Ban (Brute Force Protection)

```bash
# Install fail2ban
sudo apt install -y fail2ban

# Create LuxSwirl filter
sudo nano /etc/fail2ban/filter.d/luxswirl.conf
```

**LuxSwirl fail2ban filter**:

```ini
[Definition]
failregex = ^.*Failed login attempt from <HOST>.*$
ignoreregex =
```

**Enable LuxSwirl jail** (`/etc/fail2ban/jail.local`):

```ini
[luxswirl]
enabled = true
port = http,https
filter = luxswirl
logpath = /var/log/nginx/luxswirl-access.log
maxretry = 5
bantime = 3600
findtime = 600
```

**Restart fail2ban**:

```bash
sudo systemctl restart fail2ban
sudo fail2ban-client status luxswirl
```

### 3. Database Security

**Restrict PostgreSQL to localhost** (`/etc/postgresql/18/main/pg_hba.conf`):

```conf
# Only allow local connections
local   all             all                                     peer
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256

# Deny all other connections
host    all             all             0.0.0.0/0               reject
```

**Restart PostgreSQL**:

```bash
sudo systemctl restart postgresql
```

### 4. Regular Updates

**Enable unattended upgrades** (Ubuntu/Debian):

```bash
# Install
sudo apt install -y unattended-upgrades

# Configure
sudo dpkg-reconfigure -plow unattended-upgrades

# Test
sudo unattended-upgrades --dry-run --debug
```

### 5. Monitoring and Alerting

**Monitor disk space**:

```bash
# Install monitoring tools
sudo apt install -y sysstat ncdu

# Add to cron (daily check)
0 6 * * * df -h | grep -E '9[0-9]%|100%' && echo "Disk space critical" | mail -s "LuxSwirl Disk Alert" admin@example.com
```

______________________________________________________________________

## Monitoring LuxSwirl Itself

**Use LuxSwirl to monitor LuxSwirl** (dogfooding):

### Check 1: Server Health Endpoint

```
Check Type: http
Target: http://luxswirl_server:9000/health/ready
Expected Status: 200
Interval: 60 seconds
```

### Check 2: Database Connection

```
Check Type: postgres
Target: postgresql://luxswirl:password@timescaledb:5432/luxswirl
Query: SELECT COUNT(*) FROM check_results WHERE timestamp > NOW() - INTERVAL '5 minutes'
Interval: 300 seconds
```

### Check 3: Server Reachability

```
Check Type: http
Target: http://luxswirl_server:9000/health/ready
Expected: 200 status (validates the server is responding)
Interval: 120 seconds
```

### External Monitoring (Recommended)

**Use a separate monitoring tool** on `https://luxswirl.example.com/health/ready`, which answers `503` when the database is down (`/health` answers `200` whenever the process runs):

- Uptime Kuma (simple)
- Prometheus + Grafana (advanced)
- Third-party service (UptimeRobot, Pingdom)

Where nothing outside can reach LuxSwirl, have it call out instead: [Knowing that LuxSwirl is down](../user-guide/alerting.md#knowing-that-luxswirl-is-down).

**Why**: Avoid single point of failure (if LuxSwirl is down, it can't alert you).

______________________________________________________________________

## Backup and Disaster Recovery

```bash
sudo ./backup.sh                                # writes backups/luxswirl-<time>/
sudo ./backup.sh restore backups/luxswirl-<time>
```

A backup holds the database, `.env`, the bundled agent's credentials and nginx's site and self-signed certificate: all that a new machine needs. Keep it private, and copy it off this one. Your own certificate, in `--ssl-dir`, is not in it. Nor are other databases and roles you made in PostgreSQL: where one of yours has rights on LuxSwirl's tables, make it on the new machine before the restore, which stops at `role "..." does not exist` otherwise.

A restore puts back all of that but `.env`, and drops the live database only once the backup is in whole. A backup of an older release goes back too, one made on PostgreSQL 16 included: its database is brought up to the release that runs, as an upgrade does it. One of a newer release, or of a newer PostgreSQL, is refused, and so is one that is damaged or incomplete, before anything is changed. It needs free disk for a second copy of the database. nginx's files as they were are kept in `nginx/before-restore-<time>/`, and a certificate of your own is left in place.

**Every night**, keeping two weeks (`sudo crontab -e`):

```
0 2 * * * cd /opt/luxswirl && KEEP_DAYS=14 ./backup.sh /var/backups/luxswirl
```

**To be told when a backup fails, or is never made**, give `.env` the address of a [heartbeat](../user-guide/heartbeats.md) or a Healthchecks.io check, whose period is a day:

```
BACKUP_HEARTBEAT_URL=https://luxswirl.example.com/api/v1/ping/luxswirl_hb_...
```

**On a new machine**, with the backup copied to it:

```bash
sudo git clone https://github.com/luxardolabs/luxswirl.git /opt/luxswirl
cd /opt/luxswirl
sudo git checkout v<the backup's version>      # TAG in the backup's env file, 2026.12.1 or later
sudo grep -vE '^(DB|SERVER)_MEM_LIMIT=' <backup>/env | sudo tee .env >/dev/null    # those are of the old machine
sudo chmod 600 .env
sudo ./setup.sh
sudo ./backup.sh restore <backup>
```

Then point the name's DNS record at it. Agents keep their results while the server is away and send them when it is back.

### Disk snapshots

A copy of the database's whole volume is an alternative to `backup.sh` when the database is so large that a dump and its restore take too long, or when the machine's disks are snapshotted anyway. Otherwise use `backup.sh`: it runs while LuxSwirl does, checks what it wrote, and its dump is smaller than the volume.

A copy is good only when it is of one moment ([PostgreSQL's documentation](https://www.postgresql.org/docs/18/backup-file.html)). There are two ways:

- **Stop the database, then copy.** Any tool will do.
- **An atomic snapshot of the running database** (ZFS, Btrfs, LVM, a cloud disk). It must take the whole data directory at once, its write-ahead log (`pg_wal`) included. PostgreSQL then starts on it as after a power cut, and replays the log. A data directory spread over several disks needs one snapshot of them all at the same moment.

`tar`, `cp` or `rsync` of the volume while the database runs gives a copy that may not start, or that starts with damaged tables.

**Stop and copy** with `volume.sh`, in the directory of the install it is for. It works on that install's own volume and leaves any other LuxSwirl on the machine alone:

```bash
cd /opt/luxswirl
sudo ./volume.sh copy /var/backups/luxswirl-volume
sudo ./volume.sh try /var/backups/luxswirl-volume
```

`copy` stops LuxSwirl, copies the database's volume, `.env`, `data/` (the bundled agent's credentials) and `nginx/` (its site and certificate) into a new directory, and starts LuxSwirl again. Agents keep their results meanwhile, and send them when it is back. Cut off by Ctrl-C or a lost connection, it removes what it wrote and starts LuxSwirl again. Keep the copy private, and take it off this machine. A certificate in a `--ssl-dir` outside `nginx/` is not in it.

`try` starts the copy on its own, beside the running LuxSwirl and without touching it. The newest result is from just before the copy, and `check_results`, `agent_metrics` and `check_artifacts` are listed.

Both need room: `copy` where it writes, and `try` where Docker keeps its volumes (`/var/lib/docker` on most machines), since it unpacks the whole database a second time and removes it when it ends. Each needs the size of the database and 1 GB more, and is refused before it starts where there is less.

**Put it back.** This replaces the database that is there:

```bash
cd /opt/luxswirl
sudo ./volume.sh restore /var/backups/luxswirl-volume
```

It goes back on the release it was made with, for which it prints the steps when another is here, and with that install's password and key; anything else is refused before it changes anything, as is a damaged copy. `.env` stays as it is, and nginx's files as they were are kept in `nginx/before-restore-<time>/`. What ran before runs again, services of your own `compose.override.yml` too. If the restore is cut off once it has begun to replace the database, by a lost connection for one, LuxSwirl stays down until you run the same restore again: it then finds everything stopped, so it starts LuxSwirl and names the containers it left down. The database that is there has to shut down cleanly first. For one that cannot start any more, `volume.sh` says what to do.

**On a new machine**, with the copy brought to it:

```bash
sudo git clone https://github.com/luxardolabs/luxswirl.git /opt/luxswirl
cd /opt/luxswirl
sudo git checkout v<the copy's version>        # TAG in the copy's env file
sudo cp /var/backups/luxswirl-volume/env .env
sudo ./setup.sh
sudo /var/backups/luxswirl-volume/volume.sh restore /var/backups/luxswirl-volume
```

The last line runs the script the copy holds, on the install in the directory you are in, so it does not matter whether that release has a `volume.sh` of its own.

**An atomic snapshot** is taken with your disk's own tools, of the directory this prints:

```bash
cd /opt/luxswirl
sudo docker inspect --format '{{range .Mounts}}{{.Source}}{{end}}' "$(sudo docker compose ps -aq timescaledb)"
```

Keep `.env`, `data/` and `nginx/` with it: without the `SECURITY__FIELD_ENCRYPTION_KEY` in `.env`, no stored credential can be read again. Try it on a writable clone, never on the directory itself, since PostgreSQL writes as it starts:

```bash
sudo docker run -d --name luxswirl_try --network none -v <the clone of that directory>:/var/lib/postgresql timescale/timescaledb:latest-pg18
sleep 10
sudo docker exec luxswirl_try psql -U luxswirl -d luxswirl -c "SELECT max(timestamp) AS newest_result FROM check_results"
sudo docker rm -f luxswirl_try
```

To go back to one, stop LuxSwirl (`sudo docker compose stop`), put the snapshot in that directory's place with the disk's tools, and run `sudo ./setup.sh`.

### Manual installations

A manual installation backs up with `pg_dump -Fc`, and its `.env`; restoring follows [TimescaleDB's procedure](https://docs.timescale.com/self-hosted/latest/backup-and-restore/logical-backup/).

______________________________________________________________________

## Upgrading

### Docker Compose Upgrades

```bash
cd /opt/luxswirl
sudo git checkout main && sudo git pull
sudo ./setup.sh
```

This backs up, applies the release's migrations and restarts on the new version, the bundled agent included. **Upgrade every other agent in the same sitting**: an agent and its server run the same release.

**From 2027.01.1 or earlier, the same commands also move the database from PostgreSQL 16 to 18**: see [below](#from-postgresql-16-to-18).

An install set up by hand with `.env.prod`, before `setup.sh`: see [Update Server](server.md#update-server).

### Rollback

To the release before this one, with all that was recorded since. 2027.01.1 and earlier run on PostgreSQL 16, and this one on 18. To take the database of 18 along, put the `compose.override.yml` of [Going back to a release on PostgreSQL 16](#going-back-to-a-release-on-postgresql-16) in the install's directory after the `git checkout` of either way below. Without it the older release starts on the database as it was before the move, and what was recorded since is not in that.

To 2027.01.0 or earlier, first make each public status page that has a group with **Without tags** private, on the newer release, since the older one shows the checks it leaves out. Then, in one shell:

```bash
cd /opt/luxswirl
sudo ./backup.sh
before=2027.01.1 revision=3b8f20c6d9e1     # the release before this one, and its database's revision
```

**A. Keep everything** (recommended). The older release runs on the newer database as it is. It shows nothing of what is new, and keeps it for the next upgrade:

```bash
sudo git checkout "v$before"
sudo sed -i "s/^TAG=.*/TAG=$before/" .env
sudo docker compose up -d
sudo docker compose restart nginx          # nginx_proxy, behind a proxy of your own
```

On 2027.01.1, that is all: its database's revision is this release's too, so `./setup.sh`, backups and restores work there as usual, and B is the same as A.

On an older one, do not run `./setup.sh`: it stops at `Can't locate revision`, and what runs goes on running. A backup you make there holds everything, but at the end of its `./backup.sh restore`, 2027.01.0 stops at the same words, with the database restored and LuxSwirl stopped. This starts it (`nginx_proxy` for `nginx`, as above):

```bash
sudo docker compose up -d && sudo docker compose restart nginx
```

On a new machine, that restore first needs `sudo docker compose exec timescaledb psql -U luxswirl -c 'CREATE ROLE luxswirl_app'`.

**B. Undo the database's changes too**, so that `./setup.sh` and restores work as usual on the older release. To 2027.01.0 (`revision=c5d81f3e7a24`) this loses who is on which outage, and each agent's **Depends On**, and nothing else:

```bash
sudo docker compose stop luxswirl_server luxswirl_agent
sudo docker compose run --rm --no-deps luxswirl_server alembic -c /app/alembic.ini downgrade "$revision"
sudo git checkout "v$before"
sudo ./setup.sh
```

**Forward again**, from either: `sudo git checkout main && sudo git pull && sudo ./setup.sh`. Your other agents may stay on the newer release meanwhile.

**To the backup the upgrade made**, without what was recorded since, on 2026.12.1 or later (releases before it have no `setup.sh`):

```bash
sudo git checkout v<old version>
sudo sed -i 's/^TAG=.*/TAG=<old version>/' .env
sudo ./backup.sh restore backups/luxswirl-<time>
```

The database is then as it was at that backup: what was recorded since is gone. One made on PostgreSQL 18 goes back only on 18.

**To 2026.12.1**, only B works: with `before=2026.12.1 revision=4e8b1d7c2a90`, after you gave every check with several expected statuses one (2026.12.1 judges such a check by 200). Without the `downgrade` it does not start: it ends with `column job_configurations.average_duration does not exist`. Take your other agents back to it too.

#### From PostgreSQL 16 to 18

2027.01.2 runs on PostgreSQL 18, which does not start on a database of 16. `./setup.sh` moves it, with all it holds: your own databases and roles in it, and settings you changed, too.

- **Before anything is changed** it looks at what it finds, and stops, with LuxSwirl running on, where the move could not be made. It says what to do. Then it backs up.
- **Room**: the new database is written beside the old one, which stays. That takes as much again as the database has now, and 1 GB, where Docker keeps the volume (`/var/lib/docker` on most machines), beside what the backup takes.
- **LuxSwirl is down** while the database is copied. 5.5 GB, 17 million results, took under three minutes on a fast disk, and seven while other work kept that disk busy; `setup.sh` says what to expect. Agents keep their results and send them afterwards.
- **The two are compared** before LuxSwirl starts on the new one, and it does not where anything differs. Of every table, each chunk's too: how many rows it has, and a sum over all that they hold. Of all else: its definition, owner and rights, as `pg_dump` writes them, with roles, settings, sequences, large objects, and TimescaleDB's chunks, compression, aggregates and policies. What differs is named, and never printed, since it can hold a login.
- **The server's own database role**, where the database has one (from 2027.01.1 on), moves with its password and all it owns. A database without it gets it after the move, by the migrations, as in any upgrade ([The server's database role](server.md#the-servers-database-role)). A function of any role but a superuser runs as that role while the database is copied, never as the superuser.
- **TimescaleDB** moves in the version it has, which both images hold, and is then brought to the new image's, as at every start of the database ([TimescaleDB's version](server.md#timescaledbs-version)). The old database keeps its version. The databases `postgres` and `template1`, which every image makes, can have one from the day of the install, which the new image has not. Where nobody has a table there, the move first brings that to a newer one, once the backup is made, and says so. Before `./database.sh move` by hand, make that backup yourself.
- **Memory**: a move runs the two servers side by side, within the database's [memory limit](server.md#memory-limits), `DB_MEM_LIMIT`. `./setup.sh` writes that to `.env` before the move, where there is none: three quarters of the machine's memory. 3.1 GB, 10 million results, moved in 51 seconds under a limit of 1.5 GB. The new database gets the settings that its image writes for that limit, and room for 100 connections. Settings of your own are taken along, so one that asks for more than the limit (`shared_buffers`) needs a higher `DB_MEM_LIMIT` in `.env` first.
- **A database of your own on another server** is not moved, and stays on its PostgreSQL. `./setup.sh` still moves the one of `compose.yml`, which LuxSwirl's containers wait for; `./database.sh move`, by hand, refuses, and no backup is made of either: [A database on another machine](server.md#a-database-on-another-machine).
- **If the migrations fail** after the move, LuxSwirl goes back to PostgreSQL 16 whole: nothing of that run stays, and `setup.sh` says so. Correct what it names and run it again, which moves the database again.
- **Not compared**: the rows of a materialized view, which PostgreSQL works out again from its tables; what an extension of your own, TimescaleDB aside, keeps in tables of its own; and parentheses and casts to text in a definition, which PostgreSQL writes another way once it has read it back.
- **Not taken along**: what PostgreSQL and TimescaleDB count of themselves, which begins again (the slowest statements on the Database Health page, the record of past TimescaleDB jobs); replication slots, and whatever reads from them; and a subscription of your own is there, but off. An extension that a role made which is no superuser belongs to the superuser afterwards, and works as before. `setup.sh` names each before it stops anything.
- **Other databases in the volume**, a copy you made there for one, stay as they are, and are never taken for LuxSwirl's. `setup.sh` names each. LuxSwirl's own on PostgreSQL 18 carries a mark, the file `luxswirl-database`, and on 16 it is the one its container ran on.
- **Cut off**, by Ctrl-C, a lost connection or an error, LuxSwirl starts again on PostgreSQL 16, as it was. After a power cut it is down: run `./setup.sh` again. Until that is done, start nothing by hand: `docker compose up` serves no empty database, but it does not start yours either, and what the old containers record while the database is copied would not be in the copy. The move stops where it finds that they ran.

**Once you are sure of the new one**, a week later perhaps, remove the old:

```bash
sudo ./database.sh remove-old
```

Until then, `./setup.sh` reminds you of it at each run. Without the old one there is no going back to a release on PostgreSQL 16 but with a backup. Only PostgreSQL's own files go: what else lies there stays, and is named, a copy of a database included. Cut off, the removal is finished by the next run of `./setup.sh` or `./database.sh`. It never deletes a database that is in use, and one that was used again since the move only by the word it prints.

**What stops the move**, and what to do:

| `setup.sh` says                                                                                            | Do this                                                                                                                                                                                                                                                                                                                              |
| ---------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| your `compose.override.yml` mounts the database at `/var/lib/postgresql/data`                              | Change that target to `/var/lib/postgresql`. The same disk or directory then holds the new database, in `18/docker`. A volume with `driver_opts` needs no change                                                                                                                                                                     |
| docker compose does not take the configuration, and names `mem_limit` and `deploy.resources.limits`        | Take `deploy.resources.limits` out of your `compose.override.yml`, which an older guide of ours told you to write, and give the memory in `.env`: `DB_MEM_LIMIT`, `SERVER_MEM_LIMIT`, `NGINX_MEM_LIMIT` or `AGENT_MEM_LIMIT` ([Memory limits](server.md#memory-limits)). A limit of processors goes in the service itself: `cpus: 2` |
| the image is PostgreSQL 16                                                                                 | Take `image:` out of your `compose.override.yml`, or name a TimescaleDB image of PostgreSQL 18                                                                                                                                                                                                                                       |
| `PGDATA` is set to a directory of your own                                                                 | Take `PGDATA` out of your `compose.override.yml`, and mount what holds the database at `/var/lib/postgresql`. The database is found in its directory, and moved                                                                                                                                                                      |
| more than one database of PostgreSQL 16, and nothing says which is LuxSwirl's                              | Start the release before once, on LuxSwirl's own, or move the others out of the volume. This is asked only where the database's container is gone                                                                                                                                                                                    |
| the database does not let the script in                                                                    | `pg_hba.conf` asks for a password, and `POSTGRES_PASSWORD` in `.env` is not the one the database has. Put the right one there                                                                                                                                                                                                        |
| there is not enough room                                                                                   | Make room, or move Docker's volumes to a larger disk                                                                                                                                                                                                                                                                                 |
| the database runs as a user (`user:`) who cannot write at the volume's top                                 | Name the user its files are of, or take `user:` out                                                                                                                                                                                                                                                                                  |
| an extension that the new image does not have                                                              | Drop it, or name an image of PostgreSQL 18 that has it                                                                                                                                                                                                                                                                               |
| TimescaleDB in LuxSwirl's database, or in one of your own, is older than 2.23, the first for PostgreSQL 18 | Run the commands it prints, which bring it to a newer version on PostgreSQL 16                                                                                                                                                                                                                                                       |
| a tablespace of your own, or a database that takes no connections                                          | What it says. LuxSwirl makes neither, but a restore that was cut off leaves the second                                                                                                                                                                                                                                               |
| the new database is not as the old one, and what differs                                                   | LuxSwirl runs on the old one again. If what is named is your own and can go, drop it, and run `./setup.sh` again. If not, please report it                                                                                                                                                                                           |
| something was started while the database was being moved                                                   | Start nothing until it is done, and run `./setup.sh` again                                                                                                                                                                                                                                                                           |

**An install with `.env.prod`, set up by hand**, moves the database first and is then upgraded as [Update Server](server.md#update-server) says:

```bash
git pull
docker compose --env-file .env.prod exec -T timescaledb pg_dump -U luxswirl -Fc luxswirl > before-upgrade.dump
COMPOSE_ENV_FILES=.env.prod ./database.sh move
```

Nothing writes a `DB_MEM_LIMIT` to `.env.prod`. If you want [one](server.md#memory-limits), add the line before the move, so that the new database is set up for it.

#### Going back to a release on PostgreSQL 16

2027.01.1 and earlier run on PostgreSQL 16, and nothing takes a database from 18 back to 16. There are two ways, and the choice is what becomes of the results recorded since the upgrade.

**Without them**, on the old database, which is as it was when it was moved:

```bash
sudo git checkout v<old version>
sudo ./setup.sh
```

If you come back to a newer release later, do it with `./setup.sh`, never with `docker compose up` alone, which starts the database on PostgreSQL 18 as it was when you left it. `./setup.sh` finds two databases that both went on, says when each was last written, and asks which one to keep:

- `./database.sh move-again` keeps what was recorded on PostgreSQL 16. The other is set aside in the volume, until `./database.sh remove-old set-aside`.
- `./database.sh remove-old recorded-on-16` keeps what was recorded on PostgreSQL 18, and deletes the other for good. Stop the older release first: a database in use is never deleted.

After `./database.sh remove-old` there is no old database, and the older release does not start on this volume. A copy of the volume made on that release (`volume.sh`) goes back by the steps that `./volume.sh restore` prints. With a backup, give the release a new one, and restore the backup the upgrade made:

```bash
sudo docker compose down
sudo git checkout v<old version>
sudo sed -i -e 's/^TAG=.*/TAG=<old version>/' -e '/^VOLUME_PREFIX=/d' .env
echo 'VOLUME_PREFIX=pg16_' | sudo tee -a .env
sudo ./setup.sh
sudo ./backup.sh restore backups/luxswirl-<time>
```

**With them**, the older release runs on PostgreSQL 18 as well, given its image and mount in a `compose.override.yml`:

```yaml
services:
  timescaledb:
    image: timescale/timescaledb:latest-pg18
    volumes: !override
      - luxswirl_db_data:/var/lib/postgresql
```

Then go on as [Rollback](#rollback) says, A or B. The revision for B is `9b27e4d1a6c3` for 2026.12.7. Remove the `compose.override.yml` when you upgrade again.

### Manual Installation Upgrades

```bash
# Stop services
sudo systemctl stop luxswirl_server luxswirl-agent

# Backup database
sudo mkdir -p -m 700 /var/backups/luxswirl
sudo -u postgres pg_dump -Fc luxswirl | sudo tee /var/backups/luxswirl/pre_upgrade.dump > /dev/null

# Pull latest code
cd /opt/luxswirl
sudo -u luxswirl git pull origin main

# Activate virtualenv
sudo -u luxswirl -i
cd /opt/luxswirl
source venv/bin/activate

# Upgrade dependencies
(cd apps/backend && poetry install --only main) && (cd apps/agent && poetry install --only main)

# Re-copy shared code over the placeholders, then run migrations
cp -r apps/shared/. apps/backend/app/shared/
cp -r apps/shared/. apps/agent/app/shared/
cd apps/backend
PYTHONPATH=. python -m alembic upgrade head

# Start services
sudo systemctl start luxswirl_server luxswirl-agent

# Verify
sudo systemctl status luxswirl_server
sudo journalctl -u luxswirl_server -f
```

If the upgrade came with a newer TimescaleDB package, update the extension too, while the services are stopped: [TimescaleDB's version](server.md#timescaledbs-version).

**Rollback** to 2026.12.1, keeping what was recorded since. First give every check with several expected statuses one: 2026.12.1 judges such a check by 200. The `downgrade` comes first, while the newer code is still in place. To the release before this one, the same commands with its version and revision, from [Rollback](#rollback):

```bash
sudo systemctl stop luxswirl_server luxswirl-agent
sudo -u luxswirl -i
cd /opt/luxswirl && source venv/bin/activate
(cd apps/backend && PYTHONPATH=. python -m alembic downgrade 4e8b1d7c2a90)
git checkout v2026.12.1
(cd apps/backend && poetry install --only main) && (cd apps/agent && poetry install --only main)
cp -r apps/shared/. apps/backend/app/shared/
cp -r apps/shared/. apps/agent/app/shared/
exit
sudo systemctl start luxswirl_server luxswirl-agent
```

**PostgreSQL 18.** A manual installation goes on running on PostgreSQL 16, and moves when you choose. On Debian and Ubuntu, with PostgreSQL's own packages, the new server is made beside the old one, on port 5433. It needs room for a second copy of the database. TimescaleDB has to be 2.23 or later on both, so a database on PostgreSQL 14 goes to 16 first, by the same steps.

```bash
sudo systemctl stop luxswirl_server luxswirl-agent
sudo apt install -y postgresql-18 timescaledb-2-postgresql-16 timescaledb-2-postgresql-18
[ -d /etc/postgresql/18/main ] || sudo pg_createcluster 18 main
sudo timescaledb-tune --quiet --yes --pg-version 18 --conf-path /etc/postgresql/18/main/postgresql.conf
echo "shared_preload_libraries = 'timescaledb,pg_stat_statements'" | sudo tee -a /etc/postgresql/18/main/postgresql.conf
sudo systemctl restart postgresql@16-main postgresql@18-main
pg_lsclusters                        # 16 on port 5432, 18 on 5433, both online

sudo -u postgres bash -euo pipefail <<'MOVE'
cd /tmp
old=5432 new=5433 bin=/usr/lib/postgresql/18/bin
psql -X -p $old -d luxswirl -c 'ALTER EXTENSION timescaledb UPDATE'
version=$(psql -XAt -p $old -d luxswirl -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
$bin/pg_dumpall -p $old --globals-only | psql -Xq -p $new -d postgres     # 'role "postgres" already exists' is expected
createdb -p $new -T template0 luxswirl
psql -Xq -p $new -d luxswirl -c 'GRANT ALL PRIVILEGES ON DATABASE luxswirl TO luxswirl'
psql -Xq -v ON_ERROR_STOP=1 -p $new -d luxswirl -c "CREATE EXTENSION timescaledb VERSION '$version'"
# In the version of the old one, which the rights on it name. Left out where the old one has none.
counted=$(psql -XAt -p $old -d luxswirl -c "SELECT extversion FROM pg_extension WHERE extname = 'pg_stat_statements'")
[ -z "$counted" ] || psql -Xq -v ON_ERROR_STOP=1 -p $new -d luxswirl -c "CREATE EXTENSION pg_stat_statements VERSION '$counted'"
psql -Xq -v ON_ERROR_STOP=1 -p $new -d luxswirl -c 'SELECT timescaledb_pre_restore()'
$bin/pg_dump -p $old -Fc -Z0 luxswirl | $bin/pg_restore -p $new -d luxswirl --exit-on-error
psql -Xq -v ON_ERROR_STOP=1 -p $new -d luxswirl -c 'SELECT timescaledb_post_restore()' -c ANALYZE
[ -z "$counted" ] || psql -Xq -v ON_ERROR_STOP=1 -p $new -d luxswirl -c 'ALTER EXTENSION pg_stat_statements UPDATE' \
  -c 'GRANT EXECUTE ON FUNCTION pg_stat_statements_reset(oid, oid, bigint, boolean) TO luxswirl'
for port in $old $new; do
  psql -XAt -p $port -d luxswirl -c 'SELECT (SELECT count(*) FROM check_results), (SELECT count(*) FROM checks), (SELECT count(*) FROM timescaledb_information.chunks)'
done
MOVE
```

`pg_dump` warns of circular foreign keys, which TimescaleDB's documentation says to ignore. **Go on only when the last two lines are the same.** Then 18 takes over the port, and 16 no longer starts by itself:

```bash
sudo systemctl stop postgresql@16-main
sudo pg_conftool 16 main set port 5433
echo manual | sudo tee /etc/postgresql/16/main/start.conf
sudo pg_conftool 18 main set port 5432
sudo systemctl restart postgresql@18-main
sudo systemctl start luxswirl_server luxswirl-agent
```

What you changed in `/etc/postgresql/16/main` (`postgresql.conf`, `pg_hba.conf`) goes into `/etc/postgresql/18/main` by hand. Once you are sure of the new one: `sudo pg_dropcluster 16 main`. To go back before that, swap the ports again: what was recorded since is then gone.

To go back to the dump instead, restore `pre_upgrade.dump` by [TimescaleDB's procedure](https://docs.timescale.com/self-hosted/latest/backup-and-restore/logical-backup/) in place of the `downgrade`.

______________________________________________________________________

## Troubleshooting

### Server Won't Start

**Check logs**:

```bash
# Docker Compose
sudo docker compose logs luxswirl_server

# systemd
sudo journalctl -u luxswirl_server -f
```

**Common issues**:

1. **Database connection failed**: Verify database is running and credentials are correct
1. **Port 9000 already in use**: Check if another process is using port 9000 (`sudo netstat -tlnp | grep 9000`)
1. **Permission denied**: Ensure data directories have correct ownership (`sudo chown -R luxswirl:luxswirl /opt/luxswirl`)

### Agent Won't Connect

**Debug agent**:

```bash
# View agent logs
sudo docker compose logs luxswirl_agent

# Test server from agent container
sudo docker compose exec luxswirl_agent curl http://luxswirl_server:9000/health
```

**Common issues**:

1. **Authentication failed**: `LUXSWIRL_AUTH_KEY` is missing, mistyped, or expired. Create a fresh key in **Settings → Registration Keys**, update it in `.env`, and restart the agent.
1. **Wrong server URL**: `LUXSWIRL_SERVER_URL` must be the server's address, with no path (`https://server.example.com:9000`); the agent refuses to start on one with a path.
1. **Network isolation**: Ensure the agent can reach the server (check firewall, DNS).

### Database Performance Issues

**Check slow queries**: **Database Health** in the sidebar lists the [slowest statements](../user-guide/database-health.md#slowest-statements). When it says the database does not count them, it also says what to do.

**Solutions**:

1. Enable compression (Settings → Database Health)
1. Set retention policy (delete old data)
1. Increase database RAM (shared_buffers, effective_cache_size)
1. Use SSD instead of HDD

### SSL Certificate Issues

**Renewal failed**:

```bash
# Check certbot logs
sudo journalctl -u certbot

# Manual renewal attempt
sudo certbot renew --dry-run

# Force renewal (if within 30 days of expiry)
sudo certbot renew --force-renewal
```

**Common issues**:

1. **Port 80 blocked**: Let's Encrypt requires port 80 for HTTP-01 challenge
1. **DNS not pointing to server**: Verify A record: `dig luxswirl.example.com`
1. **Rate limit hit**: Let's Encrypt has rate limits (5 certificates per week per domain)

______________________________________________________________________

## Next Steps

**After successful installation**:

1. **Create your admin account**: on first launch the app redirects to `/setup`, which asks for the one-time token the server printed in its log, then the admin username and password (no default credentials). For unattended installs, set `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` before first boot instead; a password change is forced on first login. See [First admin and recovery](../reference/settings-reference.md#first-admin-and-recovery).
1. **Create checks**: Dashboard → Create Check
1. **Set up notifications**: Settings → Notifications
1. **Deploy additional agents**: See [Quickstart](../quickstart/quickstart.md#step-9-add-more-agents-optional)
1. **Configure database optimization**: Settings → Database Health
1. **Create status pages**: Status Pages → Create Status Page

**Documentation**:

- [User Guide](../user-guide/) - Complete feature documentation
- [FAQ](../user-guide/faq.md) - Frequently asked questions
- [SECURITY.md](../../SECURITY.md) - Security policy

**Support**:

- GitHub Issues: https://github.com/luxardolabs/luxswirl/issues
- GitHub Discussions: https://github.com/luxardolabs/luxswirl/discussions

______________________________________________________________________
