# Settings - User Guide

## Overview

The Settings section provides centralized configuration for LuxSwirl. From the Settings landing page you reach every configuration area through a grid of cards.

**Key Features:**

- **Notifications** - Configure notification providers (email, webhook, Home Assistant)
- **Alerts** - Manage alert rules and triggers
- **Registration Keys & Metrics** - Control agent registration keys and the Prometheus metrics endpoint
- **System Defaults** - Tune check intervals, timeouts, thresholds, security, and retention defaults
- **User Management** - Manage user accounts, roles, and permissions (admin only)
- **Component Library** - Brand/design-token reference (admin only)

**Access:** Click **Settings** in the sidebar, or navigate to `/settings`.

**Permissions:** Settings pages require the **Administrator** role.

> **Two kinds of settings.** Everything described here is a *runtime* setting stored in the database and editable live in the UI — changes take effect immediately. Deployment-level configuration (database URL, CORS origins, secret keys, heartbeat/sync intervals, the initial admin bootstrap) is set via environment variables at deploy time and requires a restart. Those are documented in the [Settings Reference](../reference/settings-reference.md#b-deployment-settings-environment-variables-set-at-deploy-time).

______________________________________________________________________

## Settings Navigation

The Settings landing page (`/settings`) shows a grid of cards. Each card links to a dedicated page.

### Settings Landing Page

**Path:** `/settings`

**Cards:**

- **Notifications** → `/settings/notifications`
- **Alerts** → `/settings/alerts`
- **Registration Keys & Metrics** → `/settings/registration-keys`
- **System Defaults** → `/settings/defaults`
- **User Management** → `/settings/users` (admin only)
- **Component Library** → `/settings/components` (admin only)

If statistics are available, an overview row shows counts for Notification Providers, Alert Rules, Registration Keys, and Active Users.

### Notifications

**Path:** `/settings/notifications`

**Purpose:** Configure notification providers (Email, Webhook, Home Assistant).

**Documented in:** [Notifications - User Guide](notifications.md)

**Summary:**

- Create, edit, delete notification providers
- Configure provider-specific settings (SMTP, webhook URLs)
- Enable/disable providers and test configurations

### Alerts

**Path:** `/settings/alerts`

**Purpose:** Manage alert rules and triggers.

**Documented in:** [Alerts - User Guide](alerts.md)

**Summary:**

- Create, edit, delete alert rules
- Configure trigger conditions (status change, latency threshold, SSL expiry, no data, agent offline)
- Assign alerts to checks (global or specific) and attach notification providers
- Configure recovery notifications

The list supports filtering by enabled and global status, with pagination.

### Registration Keys & Metrics

**Path:** `/settings/registration-keys`

**Purpose:** Manage agent registration keys and the Prometheus metrics endpoint (both live on this page).

**Detailed below.**

### System Defaults

**Path:** `/settings/defaults`

**Purpose:** Configure database-backed default values for checks, alerts, jobs, the system, security, general display, and metrics.

**Detailed below.**

### User Management

**Path:** `/settings/users` (reached from the **User Management** card on the Settings page; admin only)

**Purpose:** Manage user accounts, roles, and permissions.

**Summary:**

- Create, edit, delete user accounts
- Assign roles (Admin, Editor, Viewer)
- Reset passwords (with optional "must change on next login")
- Enable/disable accounts and unlock locked accounts

The list supports filtering by role, active status, and search, with pagination.

### Component Library

**Path:** `/settings/components` (admin only)

**Purpose:** Brand colors, macros, badges, buttons, and design-token reference. No configuration is stored here.

______________________________________________________________________

## Registration Keys

Registration keys control agent authentication and approval.

**Access:** Settings → Registration Keys & Metrics (`/settings/registration-keys`)

### Key Concepts

**Registration Key:**

- Shared secret used during agent first-time registration
- Agents provide the key via the `LUXSWIRL_AUTH_KEY` environment variable
- After registration, the agent receives a unique API key for ongoing authentication

**Workflow:**

1. Admin creates a registration key in the LuxSwirl UI
1. Admin deploys the agent with `LUXSWIRL_AUTH_KEY=<registration_key>`
1. Agent registers with the server using the registration key
1. Agent appears in "Pending Approval"
1. Admin approves the agent
1. Server generates a unique API key for the agent
1. Agent stores the encrypted API key locally and uses it for all subsequent requests

### Registration Keys List

Each active key has a card with its name, notes, creation date, last use and usage count. The key itself is never shown again: only its hash is stored. Add `?is_enabled=false` to the page's address to list revoked keys too, each with when and why it was revoked.

### Creating a Registration Key

1. Navigate to **Settings → Registration Keys & Metrics**
1. Click **New Registration Key**
1. **Name** (required) — friendly identifier, e.g. "Production Agents"; one line, at most 255 characters
1. **Description** (optional) — notes, at most 1,000 characters
1. Click **Create Key**
1. **Copy the key immediately** — it is shown once

The signed-in admin is recorded as who created the key, and as who revoked it.

**Security Note:** Store registration keys securely. Anyone with the key can register agents.

### Revoking a Registration Key

**Effect:** no agent registers, or recovers its own key, with this key again.

**Does NOT affect:** agents already holding their own API key.

Click **Revoke** on the key's card and confirm. The trash icon does the same, with the reason "Deleted by admin". A revoked key cannot be used again: create a new one instead. It is kept, not deleted, so its usage and revocation stay on record.

______________________________________________________________________

## Prometheus Metrics Configuration

Configure the `/metrics` endpoint for Prometheus scraping.

**Access:** Settings → Registration Keys & Metrics (`/settings/registration-keys`, same page as Registration Keys)

### Metrics Configuration Card

**Settings:**

- **Metrics Endpoint** — enable/disable `/metrics` (`metrics.enabled`, default **enabled**)
- **Require Authentication** — require a Bearer token (`metrics.auth_required`, default **off / public**)
- **Bearer Token** — the token a scraper sends when authentication is required (`metrics.bearer_token`, empty by default). It is the only credential `/metrics` accepts; with authentication on and no token set, every scrape is refused.

### Enabling/Disabling the Metrics Endpoint

- **Enabled** — endpoint active at `/metrics`
- **Disabled** — endpoint returns 404

### Configuring Authentication

**Without authentication (default):** `/metrics` is publicly accessible — recommended for internal/trusted networks.

**With authentication:** `/metrics` requires `Authorization: Bearer <token>`; unauthorized requests return 401 — recommended for public-facing servers.

### Generating a Bearer Token

1. Click **Generate New Token**
1. Copy the token from the modal (shown once)
1. Configure your Prometheus scrape config

Generating a new token invalidates the previous one — update all scrapers.

### When an agent counts as up

`luxswirl_agent_up` is 1 while the agent's last heartbeat is within three of its heartbeat intervals plus a minute, 0 after: the rule the agents page's online dot and stale highlight, the silence alerts and the admin API's `is_online` use. There is no separate timeout to set.

### Prometheus Scrape Configuration

**Without authentication:**

```yaml
scrape_configs:
  - job_name: 'luxswirl'
    static_configs:
      - targets: ['server.example.com:9000']
    metrics_path: '/metrics'
    scheme: https
```

**With authentication:**

```yaml
scrape_configs:
  - job_name: 'luxswirl'
    static_configs:
      - targets: ['server.example.com:9000']
    metrics_path: '/metrics'
    scheme: https
    authorization:
      type: Bearer
      credentials: 'your-generated-bearer-token-here'
```

### Available Metrics (selected)

- `luxswirl_check_success` - Check success/failure (1/0)
- `luxswirl_check_latency_seconds` - Check response time
- `luxswirl_agent_up` - Agent online status (1/0)
- `luxswirl_agent_stored_reports` - Report batches stored on the agent, waiting to be sent, as its latest heartbeat said (kept while the agent is stopped)
- `luxswirl_agent_dead_letters` - Report batches the server refused for good, kept on the agent; no series for an agent too old to report it
- `luxswirl_agent_subprocesses` - Processes the agent has started that are still there, dead ones nobody cleared included
- `luxswirl_agent_open_file_descriptors`, `luxswirl_agent_file_descriptor_limit` - Files and sockets the agent holds open, and the most it may
- `luxswirl_agent_container_processes`, `luxswirl_agent_container_process_limit` - Processes and threads its container holds, and its `pids_limit`; alert on their ratio (over 0.8, say), since at the limit no check can start a process. No series for an agent without a limit

What an agent and its container hold is as its latest heartbeat said, and has no series while the agent is stopped.

### When the Database Connections Run Out

The server keeps a pool of database connections, and each request or background job holds one while it reads or writes. When all of them are held, the next one waits, and every page is slow at once.

| Metric                                      | What it says                                                                      |
| ------------------------------------------- | --------------------------------------------------------------------------------- |
| `luxswirl_database_pool_max_connections`    | The most the server may hold: `DATABASE__POOL_SIZE` plus `DATABASE__MAX_OVERFLOW` |
| `luxswirl_database_pool_connections_in_use` | Held by a request or a job now                                                    |
| `luxswirl_database_pool_connections_idle`   | Open and free now                                                                 |

They show the moment of the scrape, so a rush that comes and goes between two scrapes is not seen. A pool that stays full is:

```yaml
groups:
  - name: luxswirl
    rules:
      - alert: LuxSwirlDatabasePoolFull
        expr: luxswirl_database_pool_connections_in_use >= luxswirl_database_pool_max_connections
        for: 1m
        annotations:
          summary: "LuxSwirl has every database connection in use"
```

While the pool is full, a scrape waits 5 seconds for a connection and then answers with these three alone, so the alert still has its figures. The rest are missing from that scrape. Whether `/metrics` is on, and its token, are then as the last full scrape found them. Before a first full scrape the answer is a 503. Keep Prometheus's `scrape_timeout` above 5 seconds (its default is 10).

______________________________________________________________________

## System Defaults

Configure database-backed default values. These are stored in the `settings` table and take effect immediately when saved — no restart needed.

**Access:** Settings → System Defaults (`/settings/defaults`)

### Defaults Page Layout

Settings are grouped by category:

- **Check** defaults
- **Alert** defaults
- **Job** defaults
- **Database** retention
- **Security** (grouped by subcategory: Session & Authentication, Rate Limiting, Password Complexity, Network Protection)
- **General** display settings
- **Metrics**

Each setting row shows the display name, description, an input control (text/number/checkbox/dropdown), and Save + Reset actions.

### Setting Types

- **Integer** — number input, validated against a min/max range
- **Boolean** — checkbox toggle
- **String** — text input
- **Enum** — dropdown of predefined options

### Updating a Setting

1. Find the setting in its category section
1. Change the value
1. Click **Save** (checkmark)
1. The value is validated and applied immediately

Invalid values are rejected with an inline error.

### Resetting a Setting

Click **Reset** (curved arrow) to revert a setting to its seeded default. A reset applies what the setting governs, as a save does: resetting a retention or compression setting moves its TimescaleDB policy back too.

> The tables below list the real keys and exact defaults. For the authoritative, complete list (every key, type, and validation), see the [Settings Reference](../reference/settings-reference.md#a-runtime-settings-database-backed-editable-in-the-ui).

### Check Defaults

**Category:** `check` — default values for new health checks.

- **Default Interval** (`check.default_interval`, int) — seconds between checks. Default **60**, range 10–86400.
- **Default Timeout** (`check.default_timeout`, int) — max seconds for a check. Default **10**, range 1–300.
- **Default Retry Attempts** (`check.default_retry_attempts`, int) — retries before marking failed. Default **2**, range 0–10.
- **Default Retry Interval** (`check.default_retry_interval`, int) — seconds between retries. Default **30**, range 1–300.
- **Default Expected HTTP Status** (`check.default_expected_status`, int) — Default **200**, range 100–599.
- **Default Verify SSL** (`check.default_verify_ssl`, bool) — Default **false** (allows self-signed certs).
- **Default HTTP Method** (`check.default_http_method`, enum) — GET, POST, PUT, PATCH, DELETE, HEAD. Default **GET**.

New checks inherit these; existing checks are unchanged and users can override per-check.

### Alert Defaults

**Category:** `alert` — defaults for new alert rules.

- **Default Consecutive Failures** (`alert.default_consecutive_failures`, int) — the failures in a row the form of a new Status Change alert starts with. Default **3**, range 1–100.
- **Default Notify on Recovery** (`alert.default_notify_on_recovery`, bool) — Default **true**.
- **Default Latency Threshold (ms)** (`alert.default_latency_threshold`, int) — the threshold the form of a new Latency Threshold alert starts with. Default **1000**, range 1–60000.
- **SSL Certificate Warning Days** (`alert.ssl_cert_warning_days`, int) — Default **30**, range 1–365.
- **SSL Certificate Critical Days** (`alert.ssl_cert_critical_days`, int) — Default **14**, range 1–365.

### Job Defaults

**Category:** `job` — defaults for network scans.

- **Network Scan Timeout (seconds)** (`job.network_scan_timeout`, int) — per-host timeout. Default **10**, range 1–30.
- **Network Scan Max Concurrent** (`job.network_scan_max_concurrent`, int) — Default **100**, range 10–500.

### Database Defaults

**Category:** `database` — retention, compression, how often maintenance runs and the full vacuum's hours.

- **Check Results Retention (days)** (`database.retention_days`, int) — Default **90**, or `SERVER__DEFAULT_RETENTION_DAYS` where it is set; range 7–3650.
- **Compress After (days)** (`database.compress_after_days`, int) — Default **7**, range 1–365.
- **Artifacts Retention (days)** (`database.artifacts_retention_days`, int) — Default **30**, range 1–365. Applied by the daily **Cleanup Old Check Artifacts** job and by a TimescaleDB retention policy that follows the setting.
- **Notification Logs Retention (days)** (`database.notification_logs_retention_days`, int) — Default **90**, range 0–3650; 0 keeps all. Applied by the daily **Cleanup Old Notification Logs** job.
- **Hourly Aggregates Retention (days)** (`database.hourly_aggregate_retention_days`, int) — Default **365**, range 90–1825: a status page's 90-day uptime is counted from them.
- **Daily Aggregates Retention (days)** (`database.daily_aggregate_retention_days`, int) — Default **1825**, range 90–3650.
- **Database Maintenance Interval (hours)** (`database.maintenance_interval_hours`, int) — Default **0**, range 0–168. How often the **Database Maintenance** scheduler job runs; 0 leaves it to the server's `SERVER__DATABASE_MAINTENANCE_INTERVAL_HOURS` (24). A value set here takes effect at once and wins over the variable, at every restart too, until it is reset.
- **Full Vacuum Start Hour** (`database.full_vacuum_start_hour`, int) — Default **2**, range 0–23, in the Default Timezone. From when the **Full Vacuum** scheduler job, off by default, may run ([Database Health](database-health.md#maintenance-jobs)).
- **Full Vacuum Window (hours)** (`database.full_vacuum_hours`, int) — Default **2**, range 1–24.

The hourly and daily aggregates outlive the check results they are made from: lowering Check Results Retention removes no hour or day already aggregated. A changed Check Results Retention first deletes results about six hours later.

### Security Settings

**Category:** `security` — grouped by subcategory in the UI.

#### Session & Authentication

- **Session Lifetime (days)** (`security.session_lifetime_days`, int) — Default **7**, range 1–90. Counted from sign-in, and fixed then: a change governs the sessions started after it, while a password change or reset ends the ones already running.
- **Maximum Failed Login Attempts** (`security.max_failed_attempts`, int) — Default **5**, range 3–10. A wrong current password on a password change counts as a failed login.
- **Account Lock Duration (minutes)** (`security.account_lock_duration_minutes`, int) — Default **30**, range 5–1440.

#### Rate Limiting

- **Login Rate Limit** (`security.login_rate_limit`, **string**) — password checks per IP address, at `/login` and the change-password form. Default **`10/15minutes`**.
- **API Rate Limit** (`security.api_rate_limit`, **string**) — requests per IP address to the Prometheus `/metrics` endpoint. Default **`100/minute`**.
- **Agent Registration Rate Limit** (`security.registration_rate_limit`, **string**) — agent registrations per IP address, refused keys included, and refused key recoveries per IP address (a recovery with the right registration key and recovery secret is not counted; while it is being checked it holds room, so recoveries past the limit at the same moment are answered 429 and the agent asks again at its next heartbeat). Default **`5/hour`**.

> Rate limits are strings such as `10/15minutes` or `100/minute`, not numbers; join several with `;`. A change applies from the next request, and starts every client's count for that limit afresh. Each default is the matching `SECURITY__` environment setting, so a reset returns to it. A value that is not a limit, or that allows no requests, is refused. A stored value that is not a limit (one saved before limits were checked) is ignored, and the environment's limit applies: its card shows the limit in effect, marked **Not applied** with the ignored value named, and Reset or Save puts a valid one in its place. Upgrading resets each such stored value to the environment's limit, logging the setting's key and the value it replaced.

#### Password Complexity

- **Minimum Password Length** (`security.min_password_length`, int) — Default **8**, range 6–32.
- **Require Uppercase Letter** (`security.require_uppercase`, bool) — Default **true**.
- **Require Lowercase Letter** (`security.require_lowercase`, bool) — Default **true**.
- **Require Number** (`security.require_number`, bool) — Default **true**.
- **Require Special Character** (`security.require_special_char`, bool) — Default **false**.
- **Check Against Common Passwords** (`security.check_common_passwords`, bool) — Default **true**.

These rules hold every password set by any path: the first admin at `/setup` (which also needs at least 12 characters), a user an admin creates or resets (web or admin API), and a change of one's own password. A rule turned off is not enforced; a change applies to the next password set. Whatever the rules, a password with no visible character (whitespace alone, or characters that draw nothing on their own: zero-width and other formatting characters, variation selectors, Hangul fillers, the blank braille pattern, the rest of Unicode's default-ignorable code points, and unassigned code points), or one holding a NUL or a character UTF-8 cannot encode, is refused; an invisible character between visible ones, such as the joiner inside an emoji sequence, is allowed, and so is a combining mark on its letter (an accent, a Thai or Devanagari vowel sign). A password is kept and checked in its Unicode NFC form, so the same password typed or pasted decomposed (macOS and some password managers send accented letters as a letter and a mark) signs in, and the rules, the 72-byte limit included, judge that form (the minimum length counts the shorter of the typed and the normalised form); other look-alike characters (full-width letters, ligatures) stay distinct. A change to the current password in another spelling is no new password. The forms that set a password (the change-password page, My Account, Create User) list the rules as they are stored. A password change checks the new password against these rules before the current password, so a refused new password says nothing about the current one and counts no failed attempt. A change must also pick a new password different from the current one, which keeps an admin who reset the password from knowing the one the user ends up with; this compares the two fields as normalised, so it too says nothing about the current password.

#### Network Protection (SSRF)

- **Block Cloud Metadata Endpoints** (`security.block_cloud_metadata`, bool) — Default **true**. Blocks checks targeting cloud metadata / link-local addresses (169.254.x.x, fe80::/10, AWS's fd00:ec2::254, Alibaba Cloud's 100.100.100.200, Oracle Cloud's 192.0.0.192, Azure's 168.63.129.16, and the IPv6 metadata servers fd20:ce::254 (Google), fd00:c1::a9fe:a9fe (Oracle Cloud) and fd00:a9fe:a9fe::1 (Akamai / Linode)), and the IPv6 forms that carry them. Webhook, Home Assistant and email notifications refuse this range whatever the setting.
- **Block Private Network Targets** (`security.block_private_networks`, bool) — Default **false**. Blocks private and internal addresses: RFC 1918 (10.x, 172.16-31.x, 192.168.x), IPv6 unique-local, loopback (127.x, ::1), 0.0.0.0, CGNAT (100.64.x) and local-use NAT64 (64:ff9b:1::/48), and a PostgreSQL check's unix socket; disabled by default so self-hosted users can monitor internal services. It also covers webhook and Home Assistant notifications, and the mail server of an email one: with it on, a provider whose URL is on a private network is refused when saved and each time it sends.

**How SSRF protection works:** when a check is created or updated, every address it connects to (its target, a DNS check's nameserver, a database check's connection string) is resolved to IP(s), and each IP is checked against the blocked ranges; a blocked address is rejected with a clear error, and so is a URL whose host cannot be read. The agent checks again immediately before each connection, so an existing check that now resolves into a blocked range fails at run time. A ping, TCP or HTTP/JSON check whose host resolves to both an allowed and a blocked address (a Pi-hole answering with its IPv6 link-local address, say) connects on the allowed one; a DNS or database check is refused when any of its addresses is blocked.

### General Settings

**Category:** `general` — display and UI behavior.

- **Default Timezone** (`general.timezone`, enum) — Default **UTC**. Options include UTC and major America/Europe/Asia/Australia zones.
- **Date Format** (`general.date_format`, enum) — `long` / `short` / `iso`. Default **long**.
- **Time Format** (`general.time_format`, enum) — `24h` / `12h`. Default **24h**.
- **Default Page Size** (`general.default_page_size`, int) — one of 10, 25, 50, 100, 200. Default **50**.
- **Dashboard Auto-Refresh Interval (seconds)** (`general.dashboard_refresh_interval`, int) — Default **10**, range 5–300.
- **Default Chart Time Range** (`general.default_chart_time_range`, enum) — 1h/4h/8h/12h/24h/3d/7d. Default **4h**.

### Metrics Settings

**Category:** `metrics` — also surfaced on the Registration Keys & Metrics page (see [Prometheus Metrics Configuration](#prometheus-metrics-configuration)).

- **Enable Metrics Endpoint** (`metrics.enabled`, bool) — Default **true**.
- **Require Authentication** (`metrics.auth_required`, bool) — Default **false**.
- **Bearer Token** (`metrics.bearer_token`, string) — empty by default. It is generated (**Generate New Token**), never typed in; a reset clears it.

______________________________________________________________________

## Setting Value Types and Validation

### Value Types

- **Integer (`int`)** — whole number, validated with min/max.
- **Boolean (`bool`)** — true/false checkbox.
- **String (`string`)** — text value (e.g. a rate limit like `100/minute`).

### Validation Rules

**Min/Max (numeric):**

```json
{"min": 1, "max": 3600}
```

**Enum (string or int):**

```json
{"enum": ["GET", "POST", "PUT"]}
```

Invalid values are rejected inline; the change is not saved until valid.

______________________________________________________________________

## User Management

**Path:** `/settings/users` (User Management card on the Settings page; admin only)

### Users List

The table supports filtering by **role** and **active status**, a **search** box, and pagination. Each row shows the user and actions: edit, unlock (while a lock runs), and delete; the edit panel resets a password. **Locked** shows only while the lock runs, and a deactivated account always shows **Inactive**, beside **Locked** when both hold.

### Creating a User

1. On the User Management page, click **Create User**
1. Fill in **Username** (letters A-Z, digits, `.`, `_`, `-`; one that differs from a taken username only in case is taken) and **Password** (required)
1. Choose a **Role** (Viewer, Editor, or Admin) — defaults to Viewer
1. Optionally set **Full Name**, **Active**, and **Must Change Password** (defaults to on)
1. Submit

### Editing a User

Use the edit (pencil) action to change role, full name, active status, and the must-change-password flag. The last active admin cannot be given another role or deactivated: make another user an active admin first. Deactivating a user ends their sessions and revokes their API tokens, so reactivating them brings neither back: they sign in again and make new tokens.

### Resetting a Password

Open the user with the edit (pencil) action and use **Reset Password** in the panel's Danger Zone; **Require password change on next login** starts ticked. The password policy applies, and a refused password says why in the panel. A reset signs the user out everywhere: their sessions end, and their API tokens are revoked.

### Unlocking an Account

After too many failed login attempts (see `security.max_failed_attempts`), an account locks for `security.account_lock_duration_minutes`. An admin can unlock it immediately with the unlock action. Once a lock ends, the next failed attempt starts the count again from one.

A wrong current password on a password change (the change-password page, My Account, or the forced change at first sign-in) counts as a failed sign-in, from the same budget. While the account is locked, a password change is refused with the same message as a wrong current password; on an unlocked account the right current password resets the count, as a successful sign-in does. A password change queues with the account's sign-ins and gets the same 429 below. While an account is locked its sessions are suspended, whether the lock came from a sign-in or a password change: each page sends the user to sign in. They are not deleted, so they work again once the lock ends or an admin unlocks the account.

A browser that signs in also keeps a device cookie (`__Host-sign_in_device`, HttpOnly and Secure, 90 days), signed under a key derived from `SECURITY__FIELD_ENCRYPTION_KEY`. Every password set (a change, an admin's reset, a recovery reset from the command line) revokes the device cookies the account had; signing out does not. A new field-encryption key revokes every device cookie, and each browser gets a new one at its next sign-in.

Sign-ins for one username are judged one at a time, so guesses sent in parallel each count and none is checked once the account locks. A sign-in queued more than 3 seconds behind others for the same username is refused with 429 (`LOGIN_BUSY`); trying again a moment later works.

### Deleting a User

Use the delete action and confirm. You cannot delete your own account, or the last active admin.

______________________________________________________________________

## Common Workflows

### Changing the Default Check Interval

**Goal:** New checks should run every 5 minutes instead of 1 minute.

1. Go to **Settings → System Defaults**
1. In the **Check** section, find **Default Interval**
1. Change `60` → `300`
1. Click **Save**

Only new checks are affected; existing checks are unchanged.

### Configuring Prometheus Metrics with Authentication

1. Go to **Settings → Registration Keys & Metrics**
1. Toggle **Require Authentication** on
1. Click **Generate New Token** and copy it
1. Add the token to your Prometheus scrape config (Bearer credentials)
1. Reload Prometheus and verify: `curl -H "Authorization: Bearer <token>" http://server:9000/metrics`

### Strengthening Password Policy

1. Go to **Settings → System Defaults → Security → Password Complexity**
1. Raise **Minimum Password Length** (e.g. `8` → `16`)
1. Ensure the complexity toggles you want are on (uppercase, lowercase, number; special character is off by default)
1. Keep **Check Against Common Passwords** on
1. Save each setting

New passwords enforce the rules; existing passwords are grandfathered until changed.

### Adjusting Data Retention

1. Go to **Settings → System Defaults → Database**
1. Change **Check Results Retention (days)** (e.g. `90` → `30`)
1. Save

A background job removes data older than the retention period.

______________________________________________________________________

## Troubleshooting

### Setting Not Saving

- **Validation error** — the value is outside the allowed range/enum; correct it (the error shows inline).
- **Permission denied** — Settings require the Administrator role.
- **Database issue** — check Database Health and retry.

### Reset to Default Not Working

- The current value may already equal the default, so nothing changes.
- Confirm you have the Administrator role.

### Metrics Endpoint Not Working (401 / 404)

1. Confirm the endpoint is enabled (Settings → Registration Keys & Metrics).
1. If authentication is required, verify the Bearer token in your Prometheus config; test with `curl -H "Authorization: Bearer <token>" http://server:9000/metrics`.
1. Generate a fresh token if unsure and update scrapers.
1. Verify network connectivity / firewall on port 9000.

### Registration Key Not Working

- **Revoked** — create a new key.
- **Typo** — confirm `LUXSWIRL_AUTH_KEY` matches the key from the UI exactly.

### Account Locked

After repeated failed logins or wrong current passwords on a password change, the account locks for `security.account_lock_duration_minutes`. An admin can unlock it immediately from **Settings → User Management** using the unlock action.

______________________________________________________________________

## Security Considerations

### Registration Keys

- Use unique, long, random keys (auto-generate recommended).
- Revoke compromised keys and rotate on a schedule.
- Share only via secure channels; never commit to version control.

### Metrics Bearer Tokens

- Tokens are cryptographically random and shown once.
- Rotate regularly and update all scrapers together.
- Without auth, anyone who can reach the endpoint can scrape it — keep it internal.

### Password Complexity

Defaults require at least 8 characters, an uppercase letter, a lowercase letter, and a digit, and reject common passwords. A special character is **not** required by default. Raise the minimum length and enable the special-character requirement for high-security environments.

### Rate Limiting

Rate limits are expressed as `count/period` strings (e.g. login `10/15minutes`, API `100/minute`, registration `5/hour`). Tighten them for extra protection or loosen them for legitimate high-traffic scenarios. An install made with `setup.sh` limits each client by its own address; behind a proxy in any other setup, see [Trusted Proxies](../deployment/server.md#trusted-proxies).

### Network Protection (SSRF)

Cloud-metadata blocking is on by default; private-network blocking is off by default so self-hosted users can monitor internal services. Enable **Block Private Networks** in cloud/enterprise environments to keep checks and notifications from reaching internal services. A change applies to check and provider creation and updates, and to every notification sent, immediately, and reaches every agent with its next heartbeat.

______________________________________________________________________

## Related Documentation

- [Settings Reference](../reference/settings-reference.md) - Complete key/default/validation reference plus deployment env vars
- [Notifications - User Guide](notifications.md) - Notification provider configuration
- [Alerts - User Guide](alerts.md) - Alert rule management
- [Agents - User Guide](agents.md) - Agent registration and approval
- [Checks - User Guide](checks.md) - Check configuration defaults
- [Database Health - User Guide](database-health.md) - Database performance and retention

______________________________________________________________________

## What's Next?

After configuring settings:

1. **Review Defaults** — audit System Defaults for your use case
1. **Set Up Metrics** — configure Prometheus scraping
1. **Create Registration Keys** — prepare for agent deployments
1. **Configure Security** — set password complexity and rate limits
1. **Add Users** — create accounts and assign roles
1. **Test Changes** — create a test check/alert to verify defaults
