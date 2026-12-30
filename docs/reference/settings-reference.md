# Settings Reference

LuxSwirl has **two distinct configuration systems**. This reference documents both.

| System                     | Where it lives                                                                                            | Who sets it                                                                                                                                     | When it applies                                     |
| -------------------------- | --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------- |
| **A. Runtime settings**    | The `settings` database table, seeded from `app/core/default_settings.py` (`DEFAULT_SETTINGS`)            | Administrators, via the web UI at **Settings → System Defaults** (and the dedicated Notifications / Alerts / Registration Keys & Metrics pages) | Immediately — no restart required                   |
| **B. Deployment settings** | Environment variables, parsed by Pydantic in `app/core/config.py`; template at `.env.example` (repo root) | Operators, at deploy time (`.env` file or container env)                                                                                        | At process start — **requires a restart** to change |

> Runtime settings (System A) are the ones an admin edits live in the UI. Deployment settings (System B) are infrastructure-level: database URL, CORS, secret keys, retention/heartbeat intervals, and the initial admin bootstrap. They are *not* editable from the UI/DB.

______________________________________________________________________

## A. Runtime Settings (database-backed, editable in the UI)

All runtime settings are stored in the database and editable at **Settings → System Defaults**. Changes take effect immediately. The tables below are generated directly from `DEFAULT_SETTINGS` in `app/core/default_settings.py` — every key, default, type, and validation rule below matches that source exactly. Each start gives a stored setting the default, type and validation of the release that starts, and never changes its value: a value a new rule would refuse stays until it is changed.

The eight categories are: `check`, `alert`, `system`, `job`, `database`, `security`, `general`, `metrics`.

### check

Default values applied when creating new health checks.

| Key                             | Default | Type   | Allowed / Validation                      | Description                                                                            |
| ------------------------------- | ------- | ------ | ----------------------------------------- | -------------------------------------------------------------------------------------- |
| `check.default_interval`        | 60      | int    | 10–86400                                  | Default interval in seconds between check executions                                   |
| `check.default_timeout`         | 10      | int    | 1–300                                     | Default timeout in seconds for check execution                                         |
| `check.default_retry_attempts`  | 2       | int    | 0–10                                      | Default number of retry attempts for a single check execution before marking as failed |
| `check.default_retry_interval`  | 30      | int    | 1–300                                     | Default wait time in seconds between retry attempts                                    |
| `check.default_expected_status` | 200     | int    | 100–599                                   | Default expected HTTP status code for HTTP checks                                      |
| `check.default_verify_ssl`      | false   | bool   | —                                         | Default SSL certificate verification setting (false for self-signed certs)             |
| `check.default_http_method`     | GET     | string | enum: GET, POST, PUT, PATCH, DELETE, HEAD | Default HTTP method for HTTP checks                                                    |

### alert

Default notification and alerting behavior for new alert rules.

| Key                                  | Default | Type | Allowed / Validation | Description                                                               |
| ------------------------------------ | ------- | ---- | -------------------- | ------------------------------------------------------------------------- |
| `alert.default_consecutive_failures` | 3       | int  | 1–100                | Failures in a row a new Status Change alert starts with                   |
| `alert.default_notify_on_recovery`   | true    | bool | —                    | Send notification when service recovers (comes back up)                   |
| `alert.default_latency_threshold`    | 1000    | int  | 1–60000              | Threshold in milliseconds a new Latency Threshold alert starts with       |
| `alert.ssl_cert_warning_days`        | 30      | int  | 1–365                | Trigger warning when SSL certificate expires within this many days        |
| `alert.ssl_cert_critical_days`       | 14      | int  | 1–365                | Trigger critical alert when SSL certificate expires within this many days |

### job

Defaults for network discovery scans.

| Key                               | Default | Type | Allowed / Validation | Description                                                    |
| --------------------------------- | ------- | ---- | -------------------- | -------------------------------------------------------------- |
| `job.network_scan_timeout`        | 10      | int  | 1–30                 | Timeout per host in network discovery scans                    |
| `job.network_scan_max_concurrent` | 100     | int  | 10–500               | Maximum number of parallel host scans during network discovery |

### database

Data retention and compression policies for check results and aggregates.

| Key                                         | Default | Type | Allowed / Validation | Description                                                                                                                                                                                                                                                                                                                                                                               |
| ------------------------------------------- | ------- | ---- | -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `database.retention_days`                   | 90      | int  | 7–3650               | Keep check results for this many days before deletion. Older data is automatically removed.                                                                                                                                                                                                                                                                                               |
| `database.compress_after_days`              | 7       | int  | 1–365                | Compress check results older than this many days. Compression saves 80-90% space.                                                                                                                                                                                                                                                                                                         |
| `database.artifacts_retention_days`         | 30      | int  | 1–365                | Keep what checks record (screenshots, traces) for this many days before deletion. A failed run keeps its own, and of the runs that passed only the check's newest does.                                                                                                                                                                                                                   |
| `database.notification_logs_retention_days` | 90      | int  | 0–3650               | Keep notification log records for this many days before deletion; of what a live outage, threshold or silence alert last said of a check or agent that still exists, each provider's newest records are kept whatever their age, since they decide the alert's next notification, and so is all that was said of a problem of LuxSwirl's own until 30 days after it is over. 0 keeps all. |
| `database.hourly_aggregate_retention_days`  | 365     | int  | 90–1825              | Keep hourly aggregated metrics for this many days (1 year default). 90-day uptime is counted from them.                                                                                                                                                                                                                                                                                   |
| `database.daily_aggregate_retention_days`   | 1825    | int  | 90–3650              | Keep daily aggregated metrics for this many days (5 years default).                                                                                                                                                                                                                                                                                                                       |
| `database.maintenance_interval_hours`       | 0       | int  | 0–168                | How often the Database Maintenance job runs, in hours. Set here, it wins over `SERVER__DATABASE_MAINTENANCE_INTERVAL_HOURS`, at a restart too; 0 goes back to that.                                                                                                                                                                                                                       |
| `database.full_vacuum_start_hour`           | 2       | int  | 0–23                 | The hour of the day, in the Default Timezone, from which the Full Vacuum job may run. The job is off until turned on on the Scheduler page.                                                                                                                                                                                                                                               |
| `database.full_vacuum_hours`                | 2       | int  | 1–24                 | For how many hours from its start hour the Full Vacuum job may start on a table.                                                                                                                                                                                                                                                                                                          |

### security

Authentication, rate limiting, password policy, and SSRF network protection. The UI groups these by subcategory (Session & Authentication, Rate Limiting, Password Complexity, Network Protection).

> Note: `security.login_rate_limit`, `security.api_rate_limit`, and `security.registration_rate_limit` are **strings** in `count/period` form (e.g. `10/15minutes`), not integers. Several limits can be joined with `;` (`10/minute;100/hour`). A value set here applies from the next request once it is saved, and starts every client's count for that limit afresh. Each one's default is its `SECURITY__` environment setting (see the security table below): while a setting is unchanged it follows the environment, and a reset returns to it. A value that is not a limit, allows no requests, has a period longer than a year or runs past 100 characters is refused; the same holds for the environment settings, and the server will not start on one.

#### Session & Authentication

| Key                                      | Default | Type | Allowed / Validation | Description                                                                                 |
| ---------------------------------------- | ------- | ---- | -------------------- | ------------------------------------------------------------------------------------------- |
| `security.session_lifetime_days`         | 7       | int  | 1–90                 | How long users stay logged in before requiring re-authentication                            |
| `security.max_failed_attempts`           | 5       | int  | 3–10                 | Failed sign-ins, and wrong current passwords on a password change, before the account locks |
| `security.account_lock_duration_minutes` | 30      | int  | 5–1440               | How long accounts remain locked after too many failed attempts                              |

#### Rate Limiting

| Key                                | Default        | Type   | Allowed / Validation | Description                                                                                     |
| ---------------------------------- | -------------- | ------ | -------------------- | ----------------------------------------------------------------------------------------------- |
| `security.login_rate_limit`        | `10/15minutes` | string | format: count/period | Limit per IP address on password checks: `/login` and the change-password form                  |
| `security.api_rate_limit`          | `100/minute`   | string | format: count/period | Limit per IP address on the Prometheus `/metrics` endpoint                                      |
| `security.registration_rate_limit` | `5/hour`       | string | format: count/period | Limit per IP address on agent registration (refused keys counted) and on refused key recoveries |

#### Password Complexity

| Key                               | Default | Type | Allowed / Validation | Description                                                                         |
| --------------------------------- | ------- | ---- | -------------------- | ----------------------------------------------------------------------------------- |
| `security.min_password_length`    | 8       | int  | 6–32                 | Minimum number of characters required for passwords                                 |
| `security.require_uppercase`      | true    | bool | —                    | Require at least one uppercase letter in passwords                                  |
| `security.require_lowercase`      | true    | bool | —                    | Require at least one lowercase letter in passwords                                  |
| `security.require_number`         | true    | bool | —                    | Require at least one digit in passwords                                             |
| `security.require_special_char`   | false   | bool | —                    | Require at least one special character (`!@#$%^&*()_+-=[]{}\|;:,.<>?`) in passwords |
| `security.check_common_passwords` | true    | bool | —                    | Reject passwords that appear in common password lists                               |

#### Network Protection (SSRF)

Controls which network targets a health check may point at, to prevent Server-Side Request Forgery. The target hostname is resolved to IP(s) and each IP is checked against the blocked ranges. Validation runs in **two places**: on the server when a check is created or updated, and **again on the agent at fetch time** (immediately before each connection, on every redirect hop for HTTP/JSON). The fetch-time check is what defeats DNS-rebinding and HTTP-redirect bypasses — a target that resolved to a safe IP at create time, then later resolves (or redirects) to the cloud-metadata endpoint, is blocked at the moment the agent would connect. Every address a check connects to is validated: the target, a DNS check's nameserver and a database check's connection string. The agent enforces `security.block_private_networks` as the server sets it (the checks list and every heartbeat response carry it, so a change reaches an agent within one heartbeat); the cloud-metadata range is always enforced on the agent regardless of the server toggle. Network scan jobs never reach the cloud-metadata range either (a subnet that overlaps it is refused), but they are not held to `security.block_private_networks`: sweeping private networks is their purpose.

> On the agent, ping, TCP, HTTP/JSON and database checks resolve the name themselves, drop every address in a blocked range, and connect to one that is left (TLS still verifies the certificate against the name). So nothing resolves the name again between the check and the socket. A name that also answers with a blocked address, such as a LAN host whose resolver returns its IPv6 link-local address beside its IPv4 one, is reached on the allowed address; it is refused only when every address it resolves to is blocked. A database check is stricter: it is refused when any address of a host it names is blocked. A DNS check asks a nameserver given as an address. Check traffic never goes through a proxy set in the agent's environment (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`): a proxy would resolve the name itself, out of the policy's reach. The agent's own calls to the server still use one.

| Key                               | Default | Type | Allowed / Validation | Description                                                                                                                                                                                                                                                                                                                                                              |
| --------------------------------- | ------- | ---- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `security.block_cloud_metadata`   | true    | bool | —                    | Block checks from targeting cloud metadata and link-local addresses (169.254.x.x, fe80::/10, fd00:ec2::254, 100.100.100.200, 192.0.0.192, 168.63.129.16, fd20:ce::254, fd00:c1::a9fe:a9fe, fd00:a9fe:a9fe::1), and the IPv6 forms that carry them. Prevents metadata exfiltration in cloud/container environments. Notifications refuse this range whatever the setting. |
| `security.block_private_networks` | false   | bool | —                    | Block checks and webhook / Home Assistant / email notifications from targeting private and internal addresses: RFC 1918 (10.x, 172.16-31.x, 192.168.x), IPv6 unique-local, loopback (127.x, ::1), 0.0.0.0, CGNAT (100.64.x), local-use NAT64 (64:ff9b:1::/48) and a PostgreSQL unix socket. Disabled by default since most self-hosted users monitor internal services.  |

### general

Display and UI behavior defaults.

| Key                                  | Default | Type   | Allowed / Validation                                                                                                                                                                                                             | Description                                                                           |
| ------------------------------------ | ------- | ------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `general.timezone`                   | UTC     | string | enum: UTC, America/New_York, America/Chicago, America/Denver, America/Los_Angeles, America/Phoenix, America/Anchorage, Pacific/Honolulu, Europe/London, Europe/Paris, Europe/Berlin, Asia/Tokyo, Asia/Shanghai, Australia/Sydney | Default timezone for displaying dates and times across the application.               |
| `general.date_format`                | long    | string | enum: long, short, iso                                                                                                                                                                                                           | How dates are displayed (long: November 8, 2025 / short: 11/8/2025 / iso: 2025-11-08) |
| `general.time_format`                | 24h     | string | enum: 24h, 12h                                                                                                                                                                                                                   | Format for displaying times.                                                          |
| `general.default_page_size`          | 50      | int    | enum: 10, 25, 50, 100, 200                                                                                                                                                                                                       | Default number of items to show per page in lists and tables.                         |
| `general.dashboard_refresh_interval` | 10      | int    | 5–300                                                                                                                                                                                                                            | How often the status dashboard automatically refreshes                                |
| `general.default_chart_time_range`   | 4h      | string | enum: 1h, 4h, 8h, 12h, 24h, 3d, 7d                                                                                                                                                                                               | Default time range for performance charts                                             |

### metrics

Prometheus `/metrics` endpoint configuration. Editable at **Settings → Registration Keys & Metrics**.

| Key                     | Default | Type   | Allowed / Validation | Description                                                                                |
| ----------------------- | ------- | ------ | -------------------- | ------------------------------------------------------------------------------------------ |
| `metrics.enabled`       | true    | bool   | —                    | Enable or disable the /metrics endpoint entirely                                           |
| `metrics.auth_required` | false   | bool   | —                    | Require bearer token authentication for /metrics endpoint (default: public for Prometheus) |
| `metrics.bearer_token`  | (empty) | string | —                    | The only bearer token /metrics accepts when authentication is required                     |

______________________________________________________________________

## B. Deployment Settings (environment variables, set at deploy time)

These are parsed by Pydantic in `app/core/config.py` and are **not** stored in the database or editable in the UI. Set them in your `.env` file or container environment; see `.env.example` at the repo root for a starter template. **Changing any of these requires a process/container restart.**

Environment variables use a `<GROUP>__<FIELD>` convention (double underscore nested delimiter): `SERVER__`, `DATABASE__`, `SECURITY__`, `LOG__`.

### First admin and recovery

No credential ships. The first admin comes from one of two paths, decided at startup **only while the users table is empty**; once any user exists both are ignored and the database is authoritative.

| Env Variable                  | Default | Purpose                                                                                                     |
| ----------------------------- | ------- | ----------------------------------------------------------------------------------------------------------- |
| `INITIAL_ADMIN_USERNAME`      | none    | Username of the first admin. Letters, digits, `.`, `_`, `-`.                                                |
| `INITIAL_ADMIN_PASSWORD`      | none    | Its password (12+ characters). The admin must change it at first sign-in.                                   |
| `INITIAL_ADMIN_PASSWORD_FILE` | none    | Read the password from this file (a Docker secret) instead. Set this or `INITIAL_ADMIN_PASSWORD`, not both. |

- **Both set:** the admin is created at first boot.
- **Unset, or rejected** (too short, a bad username, an unreadable file): startup does not fail. The server logs why, opens `/setup`, and prints a **one-time setup token** in its log (`admin_bootstrap … open /setup and enter the token …`). `/setup` asks for that token, so only someone who can read the server log can claim a fresh install. At `LOG__LEVEL=ERROR` the log leaves it out: `docker compose exec luxswirl_server sh -c 'cat /tmp/admin-setup-token; echo'` prints it. `/setup` returns 404 once any user exists.
- **Locked out:** `docker compose exec luxswirl_server python -m app.cli reset-password <username>` prints a temporary password once; it must be changed at the next sign-in. No email is involved.

### Trusted hosts (`ALLOWED_HOSTS`)

| Env Variable    | Default             | Purpose                                                                                                                                                                                                                                                                                                                                |
| --------------- | ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ALLOWED_HOSTS` | none (**required**) | Comma-separated Host names the server answers; any other `Host` header gets 400. List the public hostname (no scheme, no port) **and** `luxswirl_server` (plus `STACK_SUFFIX`, if set), the name the agent posts to inside the compose network. `*.example.com` admits that domain's subdomains. Unset, empty or `*` refuses to start. |

The container's own healthcheck (`http://localhost:9000/health` from inside the container) passes without `localhost` being listed; any request that arrives through a proxy is checked.

### Server (`SERVER__`)

| Env Variable                                  | Default             | Purpose                                                                                                                                                                        |
| --------------------------------------------- | ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `SERVER__CORS_ORIGINS`                        | `[]` (**required**) | **Must be set.** JSON list of allowed CORS origins — the exact public URL(s) users hit in the browser, e.g. `'["https://luxswirl.example.com:9000"]'`. No safe default exists. |
| `SERVER__HOST`                                | `0.0.0.0`           | Host/interface to bind to                                                                                                                                                      |
| `SERVER__PORT`                                | `9000`              | Port to listen on (1–65535)                                                                                                                                                    |
| `SERVER__ENVIRONMENT`                         | `development`       | `development` \| `staging` \| `production`                                                                                                                                     |
| `SERVER__WORKERS`                             | `1`                 | Number of worker processes (1–16)                                                                                                                                              |
| `SERVER__RELOAD`                              | `false`             | Auto-reload (development only)                                                                                                                                                 |
| `SERVER__DEFAULT_RETENTION_DAYS`              | `90`                | Days `database.retention_days` starts at on a new install (7–3650; 1–6 read as 7), and its Reset returns to. An existing install keeps results as long as its own setting says |
| `SERVER__DEFAULT_HEARTBEAT_INTERVAL`          | `5`                 | Default agent heartbeat interval in seconds (1–600)                                                                                                                            |
| `SERVER__DEFAULT_CHECK_SYNC_INTERVAL`         | `60`                | Default check sync interval in seconds (10–600)                                                                                                                                |
| `SERVER__AGENT_ACTIVE_WINDOW_MINUTES`         | `10`                | Consider agent active if seen within this many minutes (1–1440)                                                                                                                |
| `SERVER__LATEST_RESULTS_WINDOW_MINUTES`       | `5`                 | Show latest results from the last N minutes (1–60)                                                                                                                             |
| `SERVER__METRICS_TTL_SECONDS`                 | `300`               | Metrics considered stale after N seconds (30–3600)                                                                                                                             |
| `SERVER__JOB_RETENTION_DAYS`                  | `7`                 | How long to keep completed jobs before auto-purge (1–365)                                                                                                                      |
| `SERVER__JOB_PURGE_INTERVAL_HOURS`            | `1`                 | How often the job cleanup task runs (1–24)                                                                                                                                     |
| `SERVER__JOB_MAX_DISPATCH_PER_HEARTBEAT`      | `10`                | Max jobs dispatched per heartbeat (1–100)                                                                                                                                      |
| `SERVER__DATABASE_MAINTENANCE_INTERVAL_HOURS` | `24`                | How often the Database Maintenance scheduler job runs (1–168) while the setting `database.maintenance_interval_hours` is 0; read at each start                                 |

CORS credentials/methods/headers are also configurable (`SERVER__CORS_CREDENTIALS` default `true`, `SERVER__CORS_METHODS`/`SERVER__CORS_HEADERS` default `["*"]`).

### Database (`DATABASE__`)

| Env Variable               | Default                                                          | Purpose                                                                                                                                                                                                                                    |
| -------------------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `DATABASE__URL`            | `postgresql+asyncpg://luxswirl:luxswirl@localhost:5432/luxswirl` | Database connection URL (async driver); special characters in the password percent-encoded (`@` is `%40`)                                                                                                                                  |
| `DATABASE__APP_URL`        | empty                                                            | The server's own role, no superuser, at the same address: the migration step makes it as `DATABASE__URL`, and `compose.yml` has the server sign in there ([The server's database role](../deployment/server.md#the-servers-database-role)) |
| `DATABASE__SUPERUSER_URL`  | empty                                                            | Set by `setup.sh` for the one container that migrates, and by nobody else: the superuser's address, where `DATABASE__URL` is the server's                                                                                                  |
| `DATABASE__TLS`            | `false`                                                          | Encrypt every connection and verify the certificate; a server without TLS is refused before the login ([A database on another machine](../deployment/server.md#a-database-on-another-machine))                                             |
| `DATABASE__TLS_CA_FILE`    | empty                                                            | The authority that signed it, a PEM file in the server's container; empty, the public ones. Refused without `DATABASE__TLS`                                                                                                                |
| `DATABASE__ECHO`           | `false`                                                          | Echo SQL statements (debug)                                                                                                                                                                                                                |
| `DATABASE__POOL_SIZE`      | `20`                                                             | Connection pool size (1–100)                                                                                                                                                                                                               |
| `DATABASE__MAX_OVERFLOW`   | `10`                                                             | Max overflow connections (0–50)                                                                                                                                                                                                            |
| `DATABASE__POOL_PRE_PING`  | `true`                                                           | Verify connections before use                                                                                                                                                                                                              |
| `DATABASE__POSTGRES_MAJOR` | unset (`compose.yml` sets it)                                    | The PostgreSQL of `compose.yml`'s own database, `18`: migrations refuse that database while it is still on another. A database at another address may be on another                                                                        |

### Memory limits (`compose.yml`)

`DB_MEM_LIMIT`, `SERVER_MEM_LIMIT`, `NGINX_MEM_LIMIT` and `AGENT_MEM_LIMIT` limit what each container may take (`3072m`, `4g`; `0` is no limit): [Memory limits](../deployment/server.md#memory-limits) has the defaults and what each was measured to take.

### Security (`SECURITY__`)

`SECURITY__FIELD_ENCRYPTION_KEY` is required: the server refuses to start without it, or with a value that is not a Fernet key. Generate it once and keep it; a new key cannot read the check credentials stored under the old one. A server that generated its own key keeps it in its data directory (`data/server/field_encryption_key` beside the compose file, or `/app/data` on its volume): set the setting from that file, never a new value. The server, and `alembic upgrade`, refuse to run under a key that cannot read every stored encrypted value, and name each row it cannot read (see [Troubleshooting](../guides/troubleshooting.md#server-refuses-to-start-encrypted-values-do-not-decrypt)).

There is no shared API token. Agents authenticate with a registration key and then their own agent key; `/metrics` takes its own optional bearer token (`metrics.bearer_token`, Settings > API Keys). `SECURITY__AUTH_TOKENS` and the `/app/data/api_token` file earlier versions generated are no longer read, and both can be removed.

| Env Variable                        | Default                     | Purpose                                                                                                                                                                                                                |
| ----------------------------------- | --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SECURITY__FIELD_ENCRYPTION_KEY`    | required                    | Fernet key for encrypting sensitive DB fields (check targets, check_config, connection strings).                                                                                                                       |
| `SECURITY__AUTH_ENABLED`            | `true`                      | Enable authentication                                                                                                                                                                                                  |
| `SECURITY__LOGIN_RATE_LIMIT`        | `10/15minutes`              | Login rate limit per IP (`count/period`)                                                                                                                                                                               |
| `SECURITY__API_RATE_LIMIT`          | `100/minute`                | API rate limit per IP (`count/period`)                                                                                                                                                                                 |
| `SECURITY__AGENT_API_RATE_LIMIT`    | `600/minute`                | Per-IP limit on agent-authenticated routes (heartbeat, reports, check list, job start and results, artifacts) and on key recovery; counts refused keys too, so it bounds agent-key guessing                            |
| `SECURITY__ADMIN_API_RATE_LIMIT`    | `300/minute`                | Admin API (`/api/v1/admin`) rate limit per API token (`count/period`)                                                                                                                                                  |
| `SECURITY__REGISTRATION_RATE_LIMIT` | `5/hour`                    | Agent registration rate limit per IP (`count/period`), refused keys counted; also the limit on refused key recoveries                                                                                                  |
| `SECURITY__STATUS_PAGE_RATE_LIMIT`  | `120/minute`                | Per-IP limit on each public status page route (`/status/{slug}` and its `/partial` refresh, one budget each). An open page refreshes three times a minute, so the default lets about forty viewers share one address   |
| `SECURITY__TRUSTED_PROXY_NETWORKS`  | `["127.0.0.0/8","::1/128"]` | JSON list of trusted reverse-proxy CIDRs. `X-Forwarded-For` is honored only when the direct TCP peer is within one of these networks or is a `TRUSTED_PROXY_HOSTS` address (used for rate-limiting + audit client IP). |
| `SECURITY__TRUSTED_PROXY_HOSTS`     | `["nginx"]`                 | JSON list of trusted reverse-proxy host names, resolved in the background every 30 seconds; `X-Forwarded-For` is honored from the addresses they resolve to. A name that does not resolve trusts nothing.              |
| `SECURITY__SESSION_COOKIE_NAME`     | `luxswirl_session`          | Session cookie name (make unique if multiple apps share a subdomain)                                                                                                                                                   |
| `SECURITY__SESSION_COOKIE_HTTPONLY` | `true`                      | HTTPOnly flag (blocks JS access)                                                                                                                                                                                       |
| `SECURITY__SESSION_COOKIE_SECURE`   | `true`                      | Secure flag (HTTPS only)                                                                                                                                                                                               |
| `SECURITY__SESSION_COOKIE_SAMESITE` | `lax`                       | SameSite attribute (`strict`/`lax`/`none`)                                                                                                                                                                             |
| `SECURITY__SESSION_COOKIE_PATH`     | `/`                         | Cookie path                                                                                                                                                                                                            |

> Note: `SECURITY__LOGIN_RATE_LIMIT`, `SECURITY__API_RATE_LIMIT` and `SECURITY__REGISTRATION_RATE_LIMIT` are the defaults of the matching `security.*` settings, which govern the limit and can be changed without a restart. `SECURITY__AGENT_API_RATE_LIMIT`, `SECURITY__ADMIN_API_RATE_LIMIT` and `SECURITY__STATUS_PAGE_RATE_LIMIT` are read at startup. No setting switches a limit off, since every limited route checks a password, key or token or, for a public status page, reads every check on the page for anyone who asks; an administrator can still set a limit loose.

### Logging (`LOG__`)

Both services write one JSON object per line to stdout (the fleet logging module). Every caller field sits under `attributes`, and every line passes through the credential redactor.

| Env Variable         | Default                                                                        | Purpose                                                                                  |
| -------------------- | ------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------- |
| `LOG__LEVEL`         | `INFO`                                                                         | Root level: `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` \| `CRITICAL` (agent reads it too) |
| `LOG_LEVEL`          | `INFO`                                                                         | The same, for both services, read when `LOG__LEVEL` is not set or is no level            |
| `LOG__MODULE_LEVELS` | `{"luxswirl.services.check":"ERROR","luxswirl.services.check_result":"ERROR"}` | Per-logger levels (server), applied over the built-in third-party defaults               |
| `LOG_MODULE_LEVELS`  | —                                                                              | Per-logger levels as JSON, applied last: turn one module up at runtime without a deploy  |
| `LOG_FORMAT`         | `json`                                                                         | `text` gives a readable line for local development; anything that ships uses JSON        |

A `LOG__LEVEL` or `LOG_LEVEL` that is empty or misspelt is as if not set: the other one counts, and `INFO` when neither can be read. A misspelt level in `LOG__MODULE_LEVELS` is left out, and a value that is no JSON object leaves the defaults. `LOG_MODULE_LEVELS` is less forgiving: a level it does not know, `OFF` included, sets that logger to `INFO`, so `{"uvicorn.access":"OFF"}` turns the access log on (`CRITICAL` is the quietest level), and digits of another script (`²`) or very deep nesting stop the service at start. `LOG__FORMAT`, `LOG__ENABLE_FILE_LOG`, `LOG__LOG_DIR`, `LOG__MAX_BYTES` and `LOG__BACKUP_COUNT` do nothing: there is no file logging, and the line format is fixed.

### OpenTelemetry (`OTEL_`)

The names are OpenTelemetry's own, read by its SDK as it documents them. Nothing is sent until an endpoint is set. LuxSwirl reads those below, the per-signal forms of the `OTEL_EXPORTER_OTLP_` ones, `OTEL_SERVICE_NAME`, `OTEL_SDK_DISABLED` and `OTEL_BSP_*`. It ignores every other `OTEL_` setting. [OpenTelemetry](../user-guide/opentelemetry.md) says what is sent and what never is.

| Env Variable                        | Default                 | Read by       | Purpose                                                                     |
| ----------------------------------- | ----------------------- | ------------- | --------------------------------------------------------------------------- |
| `OTEL_EXPORTER_OTLP_ENDPOINT`       | —                       | server, agent | The collector's address, with no path: OTLP over HTTP, port 4318 as a rule  |
| `OTEL_EXPORTER_OTLP_HEADERS`        | —                       | server        | Headers a collector asks for, `name=value,name=value`                       |
| `OTEL_EXPORTER_OTLP_TIMEOUT`        | `10`                    | server, agent | Seconds a try may take, 60 at most                                          |
| `OTEL_EXPORTER_OTLP_COMPRESSION`    | `none`                  | server, agent | `gzip` sends less                                                           |
| `OTEL_TRACES_EXPORTER`              | `otlp`                  | server, agent | `none` sends no traces                                                      |
| `OTEL_METRICS_EXPORTER`             | `otlp`                  | server        | `none` sends no metrics                                                     |
| `OTEL_TRACES_SAMPLER`, `…_ARG`      | `parentbased_always_on` | server, agent | Which traces are kept: `parentbased_traceidratio` and `0.1` keep one in ten |
| `OTEL_METRIC_EXPORT_INTERVAL`       | `60000`                 | server        | Milliseconds between two sendings of the metrics, 1000 at least             |
| `OTEL_RESOURCE_ATTRIBUTES`          | —                       | server, agent | Said of all that is sent, `name=value,name=value`                           |
| `AGENT_OTEL_EXPORTER_OTLP_ENDPOINT` | the server's            | `compose.yml` | The agent's own collector. Set empty, the agent sends nothing               |
| `AGENT_OTEL_EXPORTER_OTLP_HEADERS`  | —                       | `compose.yml` | The agent's own headers; the server's are never passed to it                |

The two `AGENT_` names are `compose.yml`'s, for an agent it runs. An agent run any other way takes the `OTEL_` ones.

### Trusted Proxy Networks — what this controls

When LuxSwirl runs behind a reverse proxy (nginx, traefik, k8s ingress, AWS ALB, …), the direct TCP peer is the proxy — not the real client. `SECURITY__TRUSTED_PROXY_NETWORKS` and `SECURITY__TRUSTED_PROXY_HOSTS` tell LuxSwirl which TCP peers it can trust to set `X-Forwarded-For`; the rightmost untrusted hop in the chain is then used as the real client IP for rate limiting and audit logging.

The chain is every `X-Forwarded-For` line of the request, joined in order, so a proxy may append to the client's line or add one of its own. A hop may be a bare address, `ip:port`, `[v6]` or `[v6]:port`; the port is dropped. A hop that is none of these (`unknown`, an obfuscated name) ends the walk at the last trusted proxy read before it, because whatever stands further left may be the client's own claim.

The server's start applies `FORWARDED_ALLOW_IPS` first, an environment variable that holds the proxy's exact address (default `127.0.0.1`): from that peer, the rightmost `X-Forwarded-For` hop it does not list is the client everywhere, the sign-in included. `compose.yml` sets it to its nginx's fixed address, so an install made with `setup.sh` needs neither setting below.

Every limit kept per address counts an IPv6 client by its /48 network, the most one customer is normally given, so many addresses have one budget; an IPv4 address written as IPv6 (`::ffff:192.0.2.1`) counts as the IPv4 one. The audit log and an agent's record show the whole address.

- **Default** trusts loopback (a proxy on the same host) and whatever the name `nginx` resolves to, which in the shipped compose stack is its own nginx container. No private range is trusted by default: a client on a private network beside the server is a client, not a proxy.
- **Set** `SECURITY__TRUSTED_PROXY_HOSTS` to your proxy's name, or `SECURITY__TRUSTED_PROXY_NETWORKS` to its exact address or subnet (e.g. a single AWS ALB subnet), when it is not the shipped nginx.
- **Outside the shipped `compose.yml`, never leave the default name.** A resolver with search domains (Kubernetes, many company networks) completes the bare name `nginx`, and whichever host answers is trusted. Set `SECURITY__TRUSTED_PROXY_HOSTS` to the proxy's fully qualified name, or to `[]`.
- **Clear** both (`[]`) if LuxSwirl is exposed directly with no proxy — `X-Forwarded-For` is then ignored entirely and `request.client.host` is the real client.
- **Security note:** a client reaching the FastAPI port directly (bypassing the proxy) could otherwise send a new forged `X-Forwarded-For` on every request and get a fresh rate-limit bucket each time. The trusted-proxy gating prevents that — XFF is only honored when the direct peer is itself a trusted proxy. A proxy that is not trusted still works: its clients share its one rate-limit bucket.
