# Troubleshooting Guide

**Quick diagnosis and solutions for common LuxSwirl issues.**

______________________________________________________________________

## Table of Contents

1. [Agent Issues](#agent-issues)
1. [Server Issues](#server-issues)
1. [Check Issues](#check-issues)
1. [Database Issues](#database-issues)
1. [Web UI Issues](#web-ui-issues)
1. [SSL/HTTPS Issues](#sslhttps-issues)
1. [Performance Issues](#performance-issues)
1. [Import/Export Issues](#importexport-issues)
1. [Notification Issues](#notification-issues)
1. [Docker Issues](#docker-issues)

______________________________________________________________________

## Agent Issues

### Agent Won't Connect to Server

**Symptoms**:

- Agent logs: `Failed to push report: Connection refused`
- Server logs: No agent heartbeat received
- Web UI: Agent shows as offline or not listed

**Diagnosis**:

```bash
# Check agent logs
docker logs luxswirl_agent | tail -50

# Test server from agent container
docker exec luxswirl_agent curl http://server:9000/health
```

**Common Causes & Solutions**:

#### 1. Server not running

```bash
# Check server status
docker ps | grep server

# If not running, start it
docker compose up -d luxswirl_server
```

#### 2. Wrong server URL

```bash
# Check agent's configured URL
docker exec luxswirl_agent env | grep LUXSWIRL_SERVER_URL

# Fix in compose.yml or .env
LUXSWIRL_SERVER_URL=http://server:9000  # For Docker network
# OR
LUXSWIRL_SERVER_URL=https://server.example.com  # For external
```

#### 3. Network connectivity issue

```bash
# From agent host, test server
curl https://server.example.com/health

# Expected: {"status":"healthy"}
# If fails: Check firewall, DNS, routing
```

#### 4. Authentication failure

```bash
# Check agent credentials exist
docker exec luxswirl_agent ls -la /app/data/agent_credentials.json

# If missing or corrupted, delete it (and its key) and restart
docker exec luxswirl_agent rm /app/data/agent_credentials.json /app/data/agent_encryption.key
docker compose restart luxswirl_agent
# Agent will re-register automatically
```

#### 5. HTTPS certificate error

The agent logs `certificate verify failed`: its machine does not trust the server's certificate. See [Agents and a private certificate](nginx-ssl.md#agents-and-a-private-certificate).

#### 6. Server requires HTTPS but agent using HTTP

```bash
# Agent logs: "HTTPS required for external servers"

# Fix: Update agent URL to HTTPS
LUXSWIRL_SERVER_URL=https://server.example.com
```

**Still not working?**

```bash
# Enable debug logging
docker compose down
# With this repository's compose.yml, set in .env:
#   LOG__LEVEL=DEBUG
# In an agent's own compose file, add:
# environment:
#   LOG__LEVEL: DEBUG
docker compose up -d

# Watch logs in real-time
docker logs -f luxswirl_agent
```

______________________________________________________________________

### Agent Shows as "Pending" or "Paused"

**Symptoms**:

- Agent connects but checks don't run
- Agent logs: `403 Forbidden - Agent is pending approval`

**Solution**:

1. Web UI → Agents page
1. Find agent in "Pending Agents" section
1. Click "Approve" button
1. Agent status changes to "Active" (green)
1. Checks begin running within 60 seconds

**Related statuses**:

- **Pending**: New agent awaiting admin approval → Click "Approve"
- **Paused**: Admin paused agent → Click "Resume"
- **Disabled**: Admin disabled agent → Click "Enable"
- **Archived**: Admin archived agent (hidden from the agent list; tick "Archived" to see it) → Click "Restore", then "Enable"
- **Rejected**: Admin rejected agent → Delete and re-register

______________________________________________________________________

### Agent Restarts Keep Failing Registration

**Symptoms**:

- Agent exits with: `The credentials file ... cannot be decrypted with the agent's encryption key file /app/data/agent_encryption.key`, or `No key file at /app/data/agent_encryption.key, and the credentials file ... does not decrypt`, or that the key file `cannot be read` / `does not hold a valid key`

**Cause**: The install's key file (`/app/data/agent_encryption.key`, beside the credentials) was lost, damaged or replaced, or the credentials file came from another install. The agent stops rather than registering again over credentials it cannot read.

**Solution**: Restore the key file from the backup the credentials came from and restart. Without one, start the install over:

```bash
# Delete stored credentials and their key (agent will re-register)
docker compose stop luxswirl_agent
docker compose run --rm --no-deps --entrypoint rm luxswirl_agent -f /app/data/agent_credentials.json /app/data/agent_encryption.key

# Start agent
docker compose up -d luxswirl_agent

# Approve agent in web UI (if approval required)
```

______________________________________________________________________

### Checks Fail With "The agent could not start a process"

**Cause**: the agent's container is at its process limit (`pids_limit`), which counts threads and dead processes too. Up to release 2026.12.5 a browser's dead processes were never cleared: a container that runs synthetic checks filled up in hours, and the error read `Connection closed while reading from the driver`.

**Diagnosis**:

```bash
# Held, and the limit
docker exec luxswirl_agent cat /sys/fs/cgroup/pids.current /sys/fs/cgroup/pids.max
```

**Solutions**:

1. On release 2026.12.5 or older, upgrade the agent. Until then add `init: true` to its service, or restart it.
1. Otherwise more checks run at once than the limit holds (about 80 processes a synthetic check): raise `AGENT_PIDS_LIMIT` in `.env`, or `pids_limit` in a compose file of your own.

______________________________________________________________________

### Agent Runs Out of Memory

**Symptoms**:

- Agent container killed by OOM (Out of Memory)
- Docker logs: `Killed`
- System logs: `Out of memory: Kill process`

**Diagnosis**:

```bash
# Check memory usage
docker stats luxswirl_agent

# Number of checks assigned: the Agents page shows each agent's check count
```

**Solutions**:

**1. Too many checks (>500)**:

```bash
# Reduce checks per agent (recommended max: 500)
# Deploy additional agents and distribute checks
```

**2. Raise the container's limit** (`4g` by default): `AGENT_MEM_LIMIT=6g` in `.env`, then `./setup.sh`. For an agent of its own, `mem_limit` in its compose file.

**3. Reduce concurrent checks**:

```yaml
# compose.yml
services:
  agent:
    environment:
      MAX_CONCURRENT_CHECKS: 100  # Reduce from default 200
```

______________________________________________________________________

## Server Issues

### Server Won't Start

**Symptoms**:

- `docker compose up` fails
- Server container exits immediately
- Error in logs

**Diagnosis**:

```bash
# View startup logs
docker compose logs luxswirl_server | tail -100
```

**Common Causes & Solutions**:

#### 1. Database connection failed

```bash
# Error: "could not connect to server: Connection refused"

# Check database is running
docker compose ps timescaledb

# If not running:
docker compose up -d timescaledb

# Wait for health check (10-20 seconds)
docker compose ps timescaledb
# STATUS should show (healthy)
```

#### 2. Database credentials wrong

```bash
# Error: "FATAL: password authentication failed"

# Check .env file credentials match
cat .env | grep DATABASE
# The password in DATABASE__URL must be POSTGRES_PASSWORD, and the one the database was created with
```

For the user `luxswirl_app`, the [server's own role](../deployment/server.md#the-servers-database-role), run `./setup.sh`: it makes that role where there is none, and gives it the password in `DATABASE__APP_URL`.

#### 3. A database on another machine is refused

With `DATABASE__TLS=true` the server signs in only where it can verify the certificate. Its log says why it does not:

- `rejected SSL upgrade`: that PostgreSQL offers no TLS (`ssl = on` there).
- `certificate verify failed: unable to get local issuer certificate` (or `self-signed certificate`): `DATABASE__TLS_CA_FILE` is not the authority that signed it.
- `certificate is not valid for 'db.example.com'`: the certificate is for another name. Use the name it has in `DATABASE__URL`.

See [A database on another machine](../deployment/server.md#a-database-on-another-machine).

#### 4. Port 9000 already in use

`./setup.sh --port 9443`, or any free port.

#### 5. Missing settings

The server names the setting it lacks. `./setup.sh` adds what `.env` is missing; it refuses to make a new `SECURITY__FIELD_ENCRYPTION_KEY` for a database that already exists, since that database needs its own. Restore `.env` from a [backup](../deployment/installation.md#backup-and-disaster-recovery).

#### 6. Database schema not initialized

```bash
# Error: "relation 'agents' does not exist"

# Migrations run at deploy, never on the server's own start. Apply them in a
# one-off container of the server image, then start the server again:
docker compose run --rm luxswirl_migrate
docker compose up -d luxswirl_server
```

#### 7. The dashboard fails, and the log says "check_results_hourly is missing"

The database has no TimescaleDB, or got it after results were stored. Create the extension if it is missing ([A database on another machine](../deployment/server.md#a-database-on-another-machine)), then run `./setup.sh`: it [converts the results stored so far](../deployment/server.md#results-stored-before-timescaledb) and starts the server again.

______________________________________________________________________

### Server refuses to start: encrypted values do not decrypt

Before migrations run (`alembic upgrade head`) and again before the server serves anything, every check's target, `check_config` and connection string, every maintenance job's parameters, every heartbeat's address, every stored secret and the [outside watch](../user-guide/alerting.md#knowing-that-luxswirl-is-down)'s address, are decrypted with `SECURITY__FIELD_ENCRYPTION_KEY`. If the key cannot decrypt one of them, the upgrade or the server stops with nothing written. The log line `Refused: stored encrypted values do not decrypt` names each value as `<table>.<column> id=<row>` (the first 20, then a count). A value stored before encryption reads under any key and is never named.

**First, copy the key the env file holds now into a file of its own, `other-keys.txt`, and stop the server (`docker compose stop luxswirl_server`).** Whichever key is right, values may have been written under this one, and the env file can hold its only copy.

A changed key reaches the server only when its container is recreated: after editing the env file, run `docker compose up -d`. `docker compose restart` keeps the old key.

- **"SECURITY\_\_FIELD_ENCRYPTION_KEY is not this database's key: none of the N stored encrypted values decrypt under it"**: set `SECURITY__FIELD_ENCRYPTION_KEY` to the key the server has always used, and run `docker compose up -d`. Nothing was changed. Remove no rows.
- **"N stored encrypted values do not decrypt under SECURITY\_\_FIELD_ENCRYPTION_KEY (M do)"**: more than one key wrote this database, typically because the server once ran under another key. Neither the count nor the server can tell which key is right: only you know which key the server has always used. Set that one, keeping the one it replaces, and run `docker compose up -d`. If it still names values, each was written or edited under another key, which still reads it: a check named for one column (for example `checks.check_config`) may hold every other column under the right key. Remove no rows: re-encrypt them.

#### Re-encrypt the values other keys wrote

1. Add to `other-keys.txt` **every other key this server ever ran under**, one a line: the bare key, not the `NAME=` before it. The one the env file held when the server refused to start comes first. Look for the rest in each backup's `env` file (`./backup.sh` keeps the key there), in older copies of the env file, in a password manager, and in `data/server/field_encryption_key`. If you changed the env file already, the server's container still holds the key it last ran under until it is recreated: `docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' $(docker compose ps -aq luxswirl_server) | grep FIELD_ENCRYPTION_KEY`, adding every key it prints. A key that turns out to have written nothing does no harm, and the right key may be among them.
1. Set the right key in the env file.
1. Run the command, then start the server:

```bash
docker compose stop luxswirl_server
FRONT_SERVER_ADDRESS='' docker compose run --rm --no-deps -T luxswirl_server python -m app.scripts.reencrypt_fields < other-keys.txt
docker compose up -d
```

The command runs without the server, takes the keys on standard input (never as an argument, which `ps` and the shell history would show), and judges every stored value before writing any. Each value another key wrote is re-encrypted under `SECURITY__FIELD_ENCRYPTION_KEY` and named in the output, and any value still stored in plaintext is encrypted; values the configured key already reads are left as they are, so running it again changes nothing. Delete `other-keys.txt` once the server has started, and keep its keys somewhere private for as long as you keep a backup made before this run: that backup's values still need them.

When an upgrade is what stopped, the env file still names the version you had: put `TAG=<the new version>` beside `FRONT_SERVER_ADDRESS=''`, and run `./setup.sh` again in place of `docker compose up -d`. With `sudo`, both go after it (`sudo TAG=... docker compose run ...`), or they are dropped.

- **"N stored encrypted values decrypt under no key given: neither SECURITY\_\_FIELD_ENCRYPTION_KEY nor the K other key(s) read them"**: nothing was changed, and every such value is listed as `<table>.<column> id=<row>`. Another key wrote them. Check that K is the number of other keys you meant to give (a repeat and the right key itself are not counted), look for the missing one in the places above, and run the command again with all of them. Only when you have no other key at all, so that `other-keys.txt` would be empty, end the command with `python -m app.scripts.reencrypt_fields --no-other-key < /dev/null` instead: it lists what the right key alone does not read.

#### Remove what no key reads

This is the last step, for a key that is lost for good: it deletes the row, and for a check, a heartbeat included, its other settings, every result, artifact and alert link with it. Take a [backup](../deployment/installation.md#backup-and-disaster-recovery) first.

Remove only the rows that command listed when you gave it every key you have. Never remove a row because the server or the upgrade named it (another key may read it), nor one named by a release whose message says "nor the other key": it tried a single key.

```bash
# A check, or a heartbeat (its id is the check's): its results, artifacts and alert links go with it, and its agent reloads its checks.
docker compose exec timescaledb psql -U luxswirl -c "WITH gone AS (DELETE FROM checks WHERE id = '<id>' RETURNING agent_id) UPDATE agents SET checks_updated_at = now() WHERE id IN (SELECT agent_id FROM gone)"
# A maintenance job: queue the work again afterwards if it had not finished.
docker compose exec timescaledb psql -U luxswirl -c "DELETE FROM maintenance_jobs WHERE id = '<id>'"
# The outside watch: give its address again on the Alerting page.
docker compose exec timescaledb psql -U luxswirl -c "DELETE FROM outside_watches WHERE id = '<id>'"
```

Then run the same re-encrypt command again: the values it can read are still to be re-encrypted. When it finishes, run `docker compose up -d`, and recreate any check you removed.

A running server whose processes hold different keys can also log `Maintenance queue stopped: this job's parameters do not decrypt`, naming a `job_id`: the job stays queued and nothing behind it starts. Start every process under the same key; the next start then judges that job as above.

### Server Crashes Randomly

**Symptoms**:

- Server runs for hours/days then crashes
- No obvious error in logs
- Container restarts automatically

**Diagnosis**:

```bash
# How often it was started again, and how much it takes now
docker inspect --format '{{.RestartCount}}' luxswirl_server
docker stats luxswirl_server --no-stream
```

**Solutions**:

**1. Out of memory**: see [A Container Runs Out of Memory](#a-container-runs-out-of-memory).

**2. Too many database connections**:

```yaml
# .env - Reduce connection pool
DATABASE__POOL_SIZE=10
DATABASE__MAX_OVERFLOW=5
```

**3. TimescaleDB compression job consuming resources**:

```sql
-- Check compression job status
SELECT * FROM timescaledb_information.jobs;

-- Reduce compression frequency if needed
SELECT alter_job(job_id, schedule_interval => INTERVAL '1 day')
FROM timescaledb_information.jobs
WHERE proc_name = 'policy_compression';
```

______________________________________________________________________

### A Container Runs Out of Memory

Each container has a [memory limit](../deployment/server.md#memory-limits). Past it, the kernel ends a process in it, and the container goes on or starts again:

| Which    | What you see                                                                                                                                                                                                                                                         |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Database | `docker compose logs timescaledb`: `server process (PID 170) was terminated by signal 9: Killed`, then the statement that was running and `all server processes terminated; reinitializing`. Every connection is cut for some seconds, and no committed data is lost |
| Server   | Its log ends in the middle and starts anew. The container's restart count goes up                                                                                                                                                                                    |
| nginx    | Open pages lose their connection for a moment                                                                                                                                                                                                                        |

The kernel's log names it in every case, by its process (`postgres`, `python`, `nginx`):

```bash
sudo dmesg -T | grep -i "memory cgroup out of memory"
```

`Memory cgroup` means the container's own limit; `Out of memory` without it means that the whole machine ran out.

**Solutions**:

1. **Raise the limit** in `.env` (`DB_MEM_LIMIT`, `SERVER_MEM_LIMIT`, `NGINX_MEM_LIMIT`), then `./setup.sh`. `0` turns it off.
1. **The database is killed again and again after it moved to a smaller machine, or got a lower limit**: its settings are of the memory it was made with. Lower them as [Memory limits](../deployment/server.md#memory-limits) says.
1. **The server grows without end**: keep the limit, and report it with the log of the hour before.

______________________________________________________________________

## Check Issues

### Checks Always Timing Out

**Symptoms**:

- Check results show "Timeout after 30s"
- Checks that should succeed are failing
- Latency increasing over time

**Diagnosis**:

```bash
# Test check manually from agent host
docker exec luxswirl_agent curl -v -m 30 https://api.example.com/health

# Check agent CPU/memory
docker stats luxswirl_agent
```

**Common Causes & Solutions**:

#### 1. Target is actually slow (>30s response)

```yaml
# Increase timeout for specific check
# Web UI → Checks → Edit Check → Timeout: 60 seconds
```

#### 2. Agent overloaded (too many concurrent checks)

```bash
# Number of checks: the Agents page shows each agent's check count

# If >500: Deploy additional agent, distribute checks
# OR reduce concurrency:
# compose.yml
environment:
  MAX_CONCURRENT_CHECKS: 100  # Reduce from 200
```

#### 3. DNS resolution slow

```bash
# Test DNS from agent
docker exec luxswirl_agent dig api.example.com

# If slow, specify DNS servers:
# compose.yml
dns:
  - 8.8.8.8
  - 8.8.4.4
```

#### 4. Network latency (agent far from target)

```bash
# Measure network latency
docker exec luxswirl_agent ping -c 4 api.example.com

# If high latency (>500ms):
# Deploy agent closer to target (same region)
```

______________________________________________________________________

### Check Shows "Down" but Target is Up

**Symptoms**:

- Check fails but manual test succeeds
- Error message unclear or generic

**Diagnosis**:

```bash
# View exact error from check detail
# Web UI → Dashboard → Click check → View error message

# Test manually with same parameters
docker exec luxswirl_agent curl -v \
  -H "Header: Value" \
  -X POST \
  -d '{"key":"value"}' \
  https://api.example.com/endpoint
```

**Common Causes & Solutions**:

#### 1. Wrong expected status code

```
Error: "Expected 200, got 201"
Solution: Update check config → Expected Status: 201
```

#### 2. SSL certificate validation failing

```
Error: "SSL certificate verify failed"
Solution:
- Fix certificate (recommended)
- OR disable verification (testing only):
  Check config → Verify SSL: No
```

#### 3. HTTP method mismatch

```
Error: "405 Method Not Allowed"
Solution: Check config → Method: POST (not GET)
```

#### 4. Missing authentication headers

```
Error: "401 Unauthorized"
Solution: Check config → Headers:
  Authorization: Bearer your_token_here
```

#### 5. JSON check query wrong

```
Error: "JSONata query returned null"
Solution: Test query at https://try.jsonata.org
  - Verify path is correct
  - Check for typos in field names
  - Use quotes for keys with dots: `printers."printer.with.dots".status`
```

______________________________________________________________________

### Check Results Not Appearing

**Symptoms**:

- Check configured but no results in dashboard
- No errors in agent logs
- Check shows as never executed

**Diagnosis**:

```bash
# Check agent logs for check execution
docker logs luxswirl_agent | grep "check-name"

# Check if results are being rejected
docker logs luxswirl_server | grep "rejected"
```

**Common Causes & Solutions**:

#### 1. Agent not approved

```
Solution: Web UI → Agents → Approve agent
```

#### 2. Check interval too long

```
Check config: Interval: 300 seconds (5 minutes)
Wait 5 minutes for first result
```

#### 3. Results failing validation

```bash
# Server logs: "Validation error: check_id required"
# Agent needs update (old version sending wrong format)
docker compose pull luxswirl_agent
docker compose up -d luxswirl_agent
```

#### 4. Check disabled

```
Web UI → Checks → Edit Check → Enabled: Yes
```

______________________________________________________________________

## Database Issues

### The Database Does Not Start: "there appears to be PostgreSQL data in"

**Symptoms**, after a `git pull` or a deploy to 2027.01.2 or later:

- `docker compose logs timescaledb` says `in 18+, these Docker images are configured to store database data in a format ...` and `there appears to be PostgreSQL data in: /var/lib/postgresql`
- the container restarts again and again, and the server waits for it

**Cause**: the database is still on PostgreSQL 16, and `docker compose up` was run before `./setup.sh` moved it. Nothing is lost: PostgreSQL 18 refuses to start an empty database where another one lies.

**Solution**: in the install's directory:

```bash
sudo ./setup.sh
```

**The same, where your own `compose.override.yml` had set `PGDATA`**: the image does not see the old database in its directory, and makes an empty one. Its container then stays `unhealthy`, so LuxSwirl does not start on it, and `docker inspect luxswirl_timescaledb` says which database was not moved. Take `PGDATA` out and run `./setup.sh`: it moves your database, and sets the empty one aside in the volume.

**`docker inspect luxswirl_timescaledb` says `this is a copy of the database in ...`**: `PGDATA` names a copy of LuxSwirl's database, which would be older than the one LuxSwirl uses. Take `PGDATA` out.

See [From PostgreSQL 16 to 18](../deployment/installation.md#from-postgresql-16-to-18). To start LuxSwirl on the release before instead, check that release out first (`git checkout v<old version>`), then run its `./setup.sh`.

______________________________________________________________________

### Database Growing Too Fast

**Symptoms**:

- Disk space alerts
- Database >100 GB after short time
- Queries slowing down

**Diagnosis**:

```bash
# Check database size
docker exec luxswirl_timescaledb psql -U luxswirl -c "
  SELECT pg_size_pretty(pg_database_size('luxswirl'));
"

# Check table sizes
docker exec luxswirl_timescaledb psql -U luxswirl -d luxswirl -c "
  SELECT
    tablename,
    pg_size_pretty(pg_total_relation_size(schemaname||'.'||tablename))
  FROM pg_tables
  WHERE schemaname = 'public'
  ORDER BY pg_total_relation_size(schemaname||'.'||tablename) DESC;
"
```

**Solutions** (in order of impact):

#### 1. Enable compression (80-90% reduction)

```
Web UI → Settings → Database Health
Compress after: 7 days
Wait 24 hours for compression job to run
```

#### 2. Set retention policy (delete old data)

```
Web UI → Settings → Database Health
Retention period: 90 days
Old data deleted daily
```

#### 3. Reduce check frequency

```
Web UI → Checks → Edit checks
Increase interval: 60s → 120s
Halves data volume
```

#### 4. Delete unused checks

```
Web UI → Checks → Delete obsolete checks
```

**Manual compression** (if UI not working):

```bash
docker exec luxswirl_timescaledb psql -U luxswirl -d luxswirl -c "
  SELECT add_compression_policy('check_results', INTERVAL '7 days');
  SELECT compress_chunk(chunk)
  FROM show_chunks('check_results', older_than => INTERVAL '7 days') AS chunk;
"
```

______________________________________________________________________

### Queries Timing Out

**Symptoms**:

- Dashboard takes >10 seconds to load
- Charts don't render
- "504 Gateway Timeout" errors

**Diagnosis**:

**Database Health** (admin) lists the [slowest statements](../user-guide/database-health.md#slowest-statements) and what each costs. When no page loads, ask the database itself:

```bash
# The slowest statements
docker compose exec timescaledb psql -U luxswirl -d luxswirl -c "
  SELECT left(query, 200) AS query, calls, total_exec_time, mean_exec_time
  FROM pg_stat_statements
  ORDER BY total_exec_time DESC
  LIMIT 10;
"

# Database size
docker compose exec timescaledb psql -U luxswirl -d luxswirl -c "SELECT pg_size_pretty(pg_database_size('luxswirl'))"
```

**Solutions**:

#### 1. Enable compression (faster queries)

```
Compressed data = less disk I/O = faster queries
Web UI → Settings → Database Health → Enable compression
```

#### 2. Increase database RAM

A quarter of the memory it may take (`DB_MEM_LIMIT`), and three quarters:

```bash
docker compose exec timescaledb psql -U luxswirl -c "ALTER SYSTEM SET shared_buffers = '2GB'" -c "ALTER SYSTEM SET effective_cache_size = '6GB'"
docker compose restart timescaledb
```

#### 3. Reduce dashboard time range

```
Dashboard → Time selector → 4h (instead of 7d)
Fewer rows to query = faster load
```

#### 4. Vacuum and analyze

```bash
docker exec luxswirl_timescaledb psql -U luxswirl -d luxswirl -c "
  VACUUM ANALYZE;
"
```

______________________________________________________________________

### Database Connection Pool Exhausted

**Symptoms**:

- Errors: "FATAL: sorry, too many clients already"
- Intermittent 500 errors from API
- Server logs: "QueuePool limit exceeded"
- `luxswirl_database_pool_connections_in_use` at `luxswirl_database_pool_max_connections` on `/metrics`: [how full the pool is](../user-guide/settings.md#when-the-database-connections-run-out)

The database of `compose.yml` has room for 100 connections on any machine, since 2027.01.2, and the server opens up to 30. A smaller number is one that was set by hand, or is of a database of your own.

**Solutions**:

#### 1. Increase PostgreSQL max_connections

```bash
# Edit postgresql.conf
docker exec luxswirl_timescaledb bash -c "
  echo 'max_connections = 200' >> /var/lib/postgresql/18/docker/postgresql.conf
"

# Restart database
docker compose restart timescaledb
```

#### 2. Reduce server pool size

```yaml
# .env
DATABASE__POOL_SIZE=10  # Reduce from 20
DATABASE__MAX_OVERFLOW=5  # Reduce from 10
```

#### 3. Fix connection leaks

```bash
# Check for connections not being closed
docker exec luxswirl_timescaledb psql -U luxswirl -c "
  SELECT count(*) FROM pg_stat_activity WHERE datname='luxswirl';
"

# If consistently high (>50): Restart server
docker compose restart luxswirl_server
```

______________________________________________________________________

### `canceling statement due to lock timeout` In The Database's Log

**Symptoms:** Database Health or the database's log shows a policy (`policy_retention`, `policy_compression`) that failed with this error, mostly at the time of a backup.

**Cause:** the policy needed a table that a backup, or a long query of your own, was reading. It gives up after 2 seconds, so that nobody waits behind it, and tries again by itself.

**Solution:** none is needed while it passes. If it goes on for hours, look for what holds the table:

```bash
docker compose exec timescaledb psql -U luxswirl -c "SELECT pid, application_name, state, xact_start, left(query, 80) AS query FROM pg_stat_activity WHERE xact_start < now() - interval '10 minutes' ORDER BY xact_start"
```

End that program, or the session with `SELECT pg_terminate_backend(<pid>)`.

______________________________________________________________________

### TimescaleDB Could Not Be Updated

**Symptoms**:

- `./setup.sh`, a deploy or `./backup.sh restore` stops at `TimescaleDB 2.22.1 in the database could not be updated to 2.32.3`
- `docker compose logs timescaledb` says `luxswirl: TimescaleDB could not be updated`, below the reason

Nothing was changed, and LuxSwirl runs on the TimescaleDB it had. The reason is in the brackets of the first message, and in the `ERROR` line of the log.

**Solutions**:

#### 1. `relation "saved_privs" already exists`, or `cannot change return type of existing function`

The update makes tables and functions of its own, and something in the database has one of their names. The message and the log name it, with the statement that removes it: every such table, and of functions the one the update stopped at, so run it again afterwards, in case there is another. A function of your own beside TimescaleDB's, with other arguments, is in nobody's way. Run the statements as the database's superuser:

```bash
docker compose exec timescaledb psql -X -U luxswirl -d luxswirl
```

```sql
DROP TABLE _timescaledb_internal.saved_privs;
DROP ROUTINE public.remove_compaction_policy(regclass,boolean);
```

A line that starts with `\df+` lists functions instead: drop the one whose owner is `luxswirl_app`. Then run `./setup.sh` again.

LuxSwirl and TimescaleDB make nothing under these names. If you did not either, somebody has used the server's database role: read [SECURITY.md](../../SECURITY.md#database-access), and look at who can reach the server.

#### 2. `cannot drop view timescaledb_information.jobs because other objects depend on it`

A view of your own reads one of TimescaleDB's. The line after the error names it. Keep its definition (`\sv public.<its name>`), drop it, run `./setup.sh`, and make it again. The updates from TimescaleDB 2.30 on drop none of those views, so such a view stops only a step from before that.

______________________________________________________________________

## Web UI Issues

### Dashboard Not Loading

**Symptoms**:

- Blank page or "Loading..." forever
- Browser console errors
- 500 errors in network tab

**Diagnosis**:

```bash
# Check server logs
docker logs luxswirl_server | tail -50

# Check browser console
# Press F12 → Console tab → Look for errors
```

**Common Causes & Solutions**:

#### 1. JavaScript error

```
Browser console: "Uncaught ReferenceError: Chart is not defined"
Solution: Hard refresh browser (Ctrl+Shift+R)
Clear cache and reload
```

#### 2. Database query timeout

```
Server logs: "query timeout"
Solution: Reduce dashboard time range
OR enable database compression
```

#### 3. Too many checks (>1,000)

```
Solution: Use filters (by agent, type, or status)
Pagination helps but filtering is better
```

#### 4. Session expired

```
Symptoms: Redirect to login page
Solution: Log in again
```

______________________________________________________________________

### Check Detail Panel Not Opening

**Symptoms**:

- Click check in dashboard, nothing happens
- Panel flickers but doesn't stay open
- JavaScript errors in console

**Diagnosis**:

```
Browser console (F12) → Look for HTMX errors
Network tab → Check for 404 or 500 responses
```

**Solutions**:

#### 1. HTMX request failed

```
Network tab shows: 500 Internal Server Error
Check server logs for error details
Usually database query issue
```

#### 2. Check has no history

```
Panel shows "No data available"
Normal for newly created checks
Wait for first check execution (interval time)
```

#### 3. Browser cache issue

```
Hard refresh: Ctrl+Shift+R
Clear site data: F12 → Application → Clear storage
```

______________________________________________________________________

### Status Page Not Displaying

**Symptoms**:

- Status page URL shows 404
- Status page blank or broken
- Checks not appearing on status page

**Solutions**:

#### 1. Wrong URL

```
Correct format: https://server.example.com/status/PAGE_SLUG
Not: /status-pages/PAGE_SLUG
Check exact slug in status page settings
```

#### 2. Status page has no checks

```
Web UI → Status Pages → Edit page
Add checks to display
Save
```

#### 3. All checks marked as hidden

```
Status page settings → Unhide checks
OR add new checks
```

______________________________________________________________________

## SSL/HTTPS Issues

### Let's Encrypt Certificate Renewal Failed

**Symptoms**:

- Certificate expired
- Browser shows "Not secure"
- Certbot logs show failure

**Diagnosis**:

```bash
# Check certificate expiry
sudo certbot certificates

# Check certbot logs
sudo journalctl -u certbot
```

**Common Causes & Solutions**:

#### 1. Port 80 blocked

```
Error: "Could not bind to port 80"
Solution: Ensure nginx allows certbot challenge
  # nginx config:
  location /.well-known/acme-challenge/ {
    root /var/www/html;
  }
```

#### 2. DNS not pointing to server

```
Error: "DNS lookup failed"
Solution: Verify A record
  dig luxswirl.example.com
```

#### 3. Rate limit hit

```
Error: "too many certificates"
Solution: Wait 7 days (Let's Encrypt limit: 5 certs/week)
OR use different subdomain
```

**Manual renewal**:

```bash
sudo certbot renew --force-renewal
sudo systemctl reload nginx
```

______________________________________________________________________

### Self-Signed Certificate Errors

The browser's warning and an agent's `certificate verify failed` have one cause: the certificate `./setup.sh` makes is its own authority. [Use your own certificate](nginx-ssl.md#your-own-certificate), or [have the agent trust yours](nginx-ssl.md#agents-and-a-private-certificate).

______________________________________________________________________

## Performance Issues

### High CPU Usage

**Symptoms**:

- CPU constantly >80%
- Slow response times
- Container throttling

**Diagnosis**:

```bash
# Check CPU usage
docker stats

# Check which service
top -c
```

**Solutions**:

#### Agent high CPU:

```
1. Reduce concurrent checks:
   MAX_CONCURRENT_CHECKS=50

2. Increase check intervals:
   60s → 120s

3. Deploy more agents (horizontal scaling)
```

#### Server high CPU:

```
1. Enable database compression (reduces query load)
2. Add database indexes (if needed)
3. Reduce dashboard refresh rate (10s → 30s)
```

#### Database high CPU:

```
1. Enable compression
2. Vacuum database
3. Increase shared_buffers
4. Add more RAM
```

______________________________________________________________________

### High Memory Usage

**Symptoms**:

- Memory usage >90%
- OOM kills
- Swapping

**Diagnosis**:

```bash
docker stats --no-stream
free -h
```

**Solutions**:

#### Agent:

```yaml
# Reduce batch size
environment:
  REPORT_BATCH_SIZE: 250  # From 500
```

#### Server:

```yaml
# Reduce connection pool
environment:
  DATABASE__POOL_SIZE: 5  # From 10
```

#### Database:

Lower what PostgreSQL gives itself: [Memory limits](../deployment/server.md#memory-limits).

______________________________________________________________________

## Import/Export Issues

### Import Fails with Validation Error

**Symptoms**:

- Error: "Invalid JSON format"
- Error: "Missing required field: check_type"
- Import button shows errors

**Diagnosis**:

```bash
# Validate JSON syntax
cat checks.json | jq .

# Check for required fields
cat checks.json | jq '.checks[0]'
```

**Common Causes & Solutions**:

#### 1. JSON syntax error

```
Error: "Unexpected token"
Solution: Validate at https://jsonlint.com
Common issues: Missing commas, trailing commas
```

#### 2. Missing required fields

```json
// Required fields:
{
  "display_name": "Check Name",
  "check_type": "http",
  "target": "https://example.com",
  "interval": 60
}
```

#### 3. Invalid agent_id (UUID)

```
Error: "Invalid UUID format"
Solution: Get valid agent_id from Web UI → Agents
OR remove agent_id (will use current agent)
```

______________________________________________________________________

### Export File Empty or Missing Checks

**Symptoms**:

- Downloaded JSON has `"checks": []`
- Some checks missing from export

**Solutions**:

#### 1. Agent has no checks

```
Add checks to agent first
Then export
```

#### 2. Filtered view active

```
Clear filters before exporting
Export includes all checks (not just visible)
```

#### 3. Wrong agent selected

```
Verify correct agent in dropdown
Each agent exports separately
```

______________________________________________________________________

## Notification Issues

### Email Notifications Not Sending

**Symptoms**:

- Alerts triggered but no email received
- Error in logs: "SMTP connection failed"

**Diagnosis**:

```bash
# Test SMTP manually
docker exec luxswirl_server python -c "
import smtplib
server = smtplib.SMTP('smtp.gmail.com', 587)
server.starttls()
server.login('user@example.com', 'password')
print('SMTP connection successful')
server.quit()
"
```

**Common Causes & Solutions**:

#### 1. Wrong SMTP credentials

```
Gmail: Use App Password, not account password
Generate at: https://myaccount.google.com/apppasswords
```

#### 2. Firewall blocking port 587

```bash
# Test from server host
telnet smtp.gmail.com 587
# Should connect (Ctrl+] then quit to exit)
```

#### 3. "Less secure apps" disabled (Gmail)

```
Gmail deprecated this
Must use App Passwords instead
```

#### 4. Email provider requires allowlist

```
Some providers block automated emails
Check provider's SMTP documentation
```

______________________________________________________________________

### Webhook Notifications Fail

**Symptoms**:

- Error: "Webhook delivery failed"
- 404 or 500 errors from webhook endpoint

**Diagnosis**:

```bash
# Test webhook manually
curl -X POST -H "Content-Type: application/json" \
  -d '{"test": "message"}' \
  https://hooks.example.com/luxswirl
```

**Solutions**:

#### 1. Wrong webhook URL

```
Verify URL is correct
Test in Postman or curl first
```

#### 2. Webhook expects a specific format

The payload is fixed: a service that takes only its own message shape (Slack wants `text`, Discord `content`) answers it with an HTTP 400. Point the provider at a relay that posts on in that shape: see [Notifications](../user-guide/notifications.md#webhook-http-post).

______________________________________________________________________

## Docker Issues

### Cannot Remove Container (Device Busy)

**Symptoms**:

- `docker compose down` fails
- Error: "device or resource busy"

**Solution**:

```bash
# In the install's directory
docker compose kill
docker compose down --remove-orphans

# If it still fails, restart Docker, which restarts every container on the machine:
sudo systemctl restart docker
docker compose down --remove-orphans
```

Do not add `-v`: it deletes the database. To do that on purpose, see [Database Reset](database-reset.md).

______________________________________________________________________

### Volume Permissions Issue

**Symptoms**:

- Container fails to start
- Error: "Permission denied: '/app/data'"

**Solution**:

```bash
# Fix volume ownership
docker compose down
sudo chown -R 1000:1000 ./data/agent
docker compose up -d
```

______________________________________________________________________

### Docker Build Fails

**Symptoms**:

- `docker compose build` fails
- Error during pip install

**Solutions**:

#### 1. Network issue

```bash
# Retry with --no-cache
docker compose build --no-cache
```

#### 2. Out of disk space

```bash
# Clean up
docker system prune -a
# Removes unused images, containers, volumes
```

______________________________________________________________________

## Still Need Help?

**If none of these solutions work**:

1. **Enable debug logging**:

```bash
# .env (the server and the bundled agent both read it), then: docker compose up -d
LOG__LEVEL=DEBUG
```

2. **Collect diagnostic info**:

```bash
# System info
docker version
docker compose version
uname -a

# Container status
docker compose ps

# Logs (last 100 lines)
docker compose logs --tail=100 server > server.log
docker compose logs --tail=100 agent > agent.log
docker compose logs --tail=100 timescaledb > database.log

# Database info
docker exec luxswirl_timescaledb psql -U luxswirl -c "SELECT version();"
```

3. **Ask for help**:

- GitHub Discussions: https://github.com/luxardolabs/luxswirl/discussions
- GitHub Issues: https://github.com/luxardolabs/luxswirl/issues (for bugs)

**Include in your support request**:

- Symptom description
- What you tried
- Full error messages
- Logs (attached as files)
- Your environment (OS, Docker version, LuxSwirl version)

______________________________________________________________________
