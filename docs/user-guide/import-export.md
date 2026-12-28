# Import / Export

Import/Export backs up, restores, migrates, and templates check configurations using JSON files. It works **per agent**: an export contains all checks for one agent, and an import is applied to one agent (chosen in the UI). Use it to back up configurations, migrate checks between agents or environments (dev → staging → prod), build reusable templates, version-control config in git, and bulk-create/update checks without manual entry.

**Access:** **Agents** page → an agent's **Import / Export** button (between Edit and View Checks on the agent card). Requires an **admin** account.

**Exported:** each check's whole configuration — name, type, target, where it runs (its assignment mode and agent selector), interval, timeout, retries and their interval, notification resend, enabled status, description, tags, every type's own settings (HTTP method and SSL verification, JSON path, DNS record type and nameserver, database connection string and query, synthetic script), and what the check depends on. An export imported onto another agent recreates its checks as they were. A check that holds a value today's limits refuses (a tag longer than 100 characters, stored by an older version) is exported as it is; the import refuses that entry and names it.

**Not exported:** historical check results and metrics, alert configurations, agent metadata (hostname, API keys, approval status), and notification providers.

______________________________________________________________________

## Exporting

Open the panel and click **Download JSON** — a one-click operation that includes all checks (enabled and disabled). The file is named `{agent_id}-checks-{timestamp}.json`, where the timestamp is `YYYYMMDD-HHMMSS` (e.g. `prod-web-01-checks-20250111-143022.json`).

```json
{
  "agent_id": "abc123-def456-ghi789",
  "agent_hostname": "prod-web-01.example.com",
  "total_checks": 1,
  "checks": [
    {
      "name": "api_health",
      "check_type": "http",
      "target": "https://api.example.com/health",
      "interval": 60,
      "timeout": 5,
      "retry_attempts": 2,
      "enabled": true,
      "description": "Production API health endpoint",
      "http_method": "GET",
      "expected_status": 200,
      "json_path": null,
      "expected_value": null,
      "tags": ["production", "critical"]
    }
  ]
}
```

`agent_id`, `agent_hostname`, and `total_checks` are **informational only** — on import, checks go to the agent you select in the UI, not the one named in the file. That's what lets you export from one agent and import to another.

### Check fields

| Field                                | Type   | Required for import       | Default | Notes                                                                           |
| ------------------------------------ | ------ | ------------------------- | ------- | ------------------------------------------------------------------------------- |
| `name`                               | string | **Yes**                   | —       | Unique within the agent                                                         |
| `check_type`                         | string | **Yes**                   | —       | `http`, `ping`, `tcp`, `json`, `dns`, `mysql`, `postgres`, `synthetic`          |
| `target`                             | string | **Yes**                   | —       | URL / host / connection string, per type (below)                                |
| `interval`                           | int    | No                        | 60      | Seconds between runs                                                            |
| `uses_agent_interval`                | bool   | No                        | false   | `true`: the check runs at its agent's interval, and `interval` is ignored       |
| `timeout`                            | int    | No                        | 5       | Seconds per run                                                                 |
| `retry_attempts`                     | int    | No                        | 2       | Retries before marking down                                                     |
| `enabled`                            | bool   | No                        | true    | —                                                                               |
| `description`                        | string | No                        | —       | —                                                                               |
| `http_method`                        | string | No (HTTP only)            | —       | GET, POST, …                                                                    |
| `expected_status`                    | int    | No (HTTP, JSON)           | —       | Expected HTTP status                                                            |
| `accepted_statuses`                  | list   | No (HTTP, JSON)           | —       | Several statuses in its place: `["200", "401", "2xx"]`                          |
| `headers`                            | object | No (HTTP, JSON)           | —       | Header names and values. An export leaves the values out unless asked (below)   |
| `body`                               | string | No (HTTP, JSON)           | —       | The request's body, left out likewise                                           |
| `connect_to`                         | string | No (HTTP, JSON)           | —       | Address and port to connect to: `10.0.0.5:443`                                  |
| `left_out`                           | list   | No                        | —       | What an export left out: `headers.<name>`, `body`                               |
| `assertions`                         | list   | No (HTTP, JSON)           | —       | `[{"on": "body", "op": "contains", "value": "OK"}]`; JSON: `query` for `on`     |
| `keep_failed_answer`                 | bool   | No (HTTP, JSON)           | —       | `true` stores the first 4 KB of the answer when the check fails                 |
| `tls`                                | bool   | No (TCP only)             | —       | `true` finishes a TLS handshake and reports the certificate                     |
| `json_path`                          | string | No (JSON only)            | —       | JSONata query                                                                   |
| `expected_value`                     | string | No (JSON only)            | —       | Expected value for comparison                                                   |
| `tags`                               | list   | No                        | —       | Up to 100 strings, each one line of at most 100 characters                      |
| `retry_interval_seconds`             | int    | No                        | 30      | Seconds between retries                                                         |
| `resend_notification_after`          | int    | No                        | —       | Failures in a row since the last notification before it is sent again           |
| `verify_ssl`                         | bool   | No (HTTP, JSON)           | —       | `false` skips certificate verification                                          |
| `record_type`                        | string | No (DNS only)             | —       | A, AAAA, MX, TXT, …                                                             |
| `nameserver`                         | string | No (DNS only)             | —       | The IP address of the resolver to ask                                           |
| `port`                               | int    | No (DNS and TCP only)     | —       | DNS: the resolver's port. TCP: the port, when `target` does not hold it         |
| `expect_value`                       | string | No (DNS only)             | —       | An answer the record must contain                                               |
| `connection_string`                  | string | No (MySQL, PostgreSQL)    | —       | `mysql://user:pass@host:3306/db` or `postgresql://…`                            |
| `query`                              | string | No (MySQL, PostgreSQL)    | —       | The SQL to run                                                                  |
| `script_code`                        | string | No (synthetic only)       | —       | The Playwright script                                                           |
| `script_ref`                         | string | No (synthetic)            | —       | Shared script it runs, by name, in place of `script_code`                       |
| `script_params`                      | object | No (synthetic)            | —       | What its script is given as `params`                                            |
| `script_secrets`                     | list   | No (synthetic)            | —       | Names of the secrets its script is given                                        |
| `assignment_mode`                    | string | No                        | manual  | `manual`, `replicate` or `distribute`; Replace leaves it as it is when left out |
| `agent_selector`                     | object | With replicate/distribute | —       | The agents the check reaches, e.g. `{"tags": ["prod"]}`; none for manual        |
| `depends_on`                         | string | No                        | —       | Name of the check, on the agent you import onto, this one depends on            |
| `depends_on_check_id`                | UUID   | No                        | —       | Id of another agent's check this one depends on (not with `depends_on`)         |
| `latency_warn_ms`, `latency_fail_ms` | int    | No                        | —       | Milliseconds past which the check is degraded, and past which a run fails       |

The minimal valid check is `name` + `check_type` + `target`; everything else takes the defaults:

```json
{ "checks": [ { "name": "simple_check", "check_type": "http", "target": "https://example.com" } ] }
```

### Target format by type

| Type        | Target                                 | Per-type JSON                                            |
| ----------- | -------------------------------------- | -------------------------------------------------------- |
| `http`      | `https://example.com`                  | adds `http_method`, `expected_status`                    |
| `json`      | `https://api.example.com/data`         | adds `json_path`, `expected_value`                       |
| `ping`      | `192.168.1.100`                        | —                                                        |
| `tcp`       | `redis.example.com:6379` (`host:port`) | —                                                        |
| `dns`       | `example.com`                          | adds `record_type`, `nameserver`, `port`, `expect_value` |
| `mysql`     | `db.example.com`                       | adds `connection_string`, `query`                        |
| `postgres`  | `db.example.com`                       | adds `connection_string`, `query`                        |
| `synthetic` | `https://example.com`                  | adds `script_code`                                       |

```json
// HTTP — method + expected status
{ "name": "http_check", "check_type": "http", "target": "https://example.com",
  "http_method": "POST", "expected_status": 201, "tags": ["web"] }

// JSON — JSONata query + expected value
{ "name": "json_api_check", "check_type": "json", "target": "https://api.example.com/data",
  "http_method": "GET", "expected_status": 200,
  "json_path": "data.users[0].status", "expected_value": "active", "tags": ["api", "validation"] }

// TCP — host:port
{ "name": "redis_port", "check_type": "tcp", "target": "redis.example.com:6379",
  "timeout": 5, "tags": ["infrastructure", "redis"] }

// MySQL / PostgreSQL — connection string and query
{ "name": "mysql_connection", "check_type": "mysql", "target": "db.example.com",
  "connection_string": "mysql://user:pass@db.example.com:3306/database",
  "query": "SELECT 1", "timeout": 15, "tags": ["database", "mysql"] }

// A check that depends on another check of the same agent
{ "name": "api_login", "check_type": "http", "target": "https://api.example.com/login",
  "depends_on": "api_health" }
```

One import takes at most 10,000 checks, and at most 50,000 assertions over all of them, whose regular expressions hold at most 500,000 characters together. A larger file is refused whole: split its `checks` into several.

A dependency is linked once every entry is made, so a whole chain (switch, hypervisor, VM, service) links in whatever order its checks are in the file. Of entries that contradict each other (a loop), the first in the file is linked. A parent that cannot be linked never stops the check from being made: the result lists it apart from the errors, under **Imported, but not linked to the parent named**, with the reason (the agent has no check of that name, the link would make a loop, or a chain of more than 8 checks) and whether the check keeps the parent it had.

> ⚠️ Synthetic checks run arbitrary Python and are admin-only — importing them is discouraged for security. See [SECURITY.md](../../SECURITY.md).

______________________________________________________________________

## Importing

Pick a mode, **drag and drop** a `.json` file onto the drop zone (or click it to browse — the file browser filters to `.json`), then click **Import Checks**. The result shows counts for **created**, **updated**, **skipped**, and any **failed** (with the first 50 error messages), each entry counted once, and the checks that were imported but **not linked to the parent named**; when any was skipped, failed or not linked, the result stays on screen until you reload the page. Each check is validated on its own: an entry with an unknown `check_type` or `http_method` is reported in **errors** and the rest still import. If the whole import fails (invalid JSON, no checks, agent not found), an error card explains why.

| Mode                | New checks | Existing checks (matched by `name`) |
| ------------------- | ---------- | ----------------------------------- |
| **Merge** (default) | Created    | **Skipped**, left unchanged         |
| **Replace**         | Created    | **Updated** to the file's values    |

Replace changes the settings the entry names, and only those: one it leaves out (an export made before the setting was exported, or a hand-written entry) keeps the check's current value (but see [headers and bodies](#security) for an entry that moves a check). One it names as `null` is cleared, and an export writes every setting a check does not have as `null`, so replacing from a backup puts each check in it back as it was. A `null` for a setting every check has (`name`, `check_type`, `target`, `interval`, `timeout`, `retry_attempts`, `retry_interval_seconds`, `enabled`) is that entry's error; a `null` `assignment_mode` leaves the check where it runs. A `manual` entry never clears the agent selector a check keeps for when its mode is changed back. For a new check, `null` is the same as leaving an optional setting out. The defaults in the table above are a new check's. `interval` and `uses_agent_interval` say one thing, how often the check runs, so an entry changes it when it names an `interval` or sets `uses_agent_interval` to `true`. `"uses_agent_interval": false` with no `interval` says the check has an interval of its own: it keeps the one it has, and a check that ran at its agent's interval takes the default, 60 seconds.

```
Existing: api_health, database_ping        Import file: api_health, web_homepage, dns_check
Merge   → created web_homepage, dns_check;  skipped api_health         (total 4)
Replace → updated api_health;               created web_homepage, dns_check  (total 4)
```

> ⚠️ **Replace overwrites existing check configurations and cannot be undone.** Always export a backup before using Replace.

Matching is by **exact, case-sensitive** `name` — `api_health` and `API_Health` are different checks, so a Replace that "isn't updating" usually means the name doesn't match the existing check.

### Import errors

Import validates JSON syntax, the required fields (`name`, `check_type`, `target`), the check type, field types, and each setting's range (an interval of 1 to 86,400 seconds, a timeout of 1 to 300, 0 to 10 retries). It does **not** test target reachability or credential validity — so test imported checks (ideally on a staging agent) before relying on them.

| Error                                 | Cause                                         | Fix                                                                       |
| ------------------------------------- | --------------------------------------------- | ------------------------------------------------------------------------- |
| `Invalid JSON file: Unexpected token` | Not valid JSON (syntax, encoding, corruption) | Validate with `jq .`; ensure UTF-8; remove anything before/after the JSON |
| `No checks found in file`             | Missing top-level `checks` array              | Add a `checks` array with ≥1 object                                       |
| `Missing check name`                  | A check object has no `name`                  | Add a unique `name` to every check                                        |
| `Invalid check_type`                  | Unsupported type                              | Use one of the eight valid types (case-sensitive)                         |
| `Missing target`                      | A check object has no `target`                | Add a `target` matching the type                                          |
| `Agent not found`                     | Target agent doesn't exist / was deleted      | Verify the agent on the Agents page (must be active)                      |

The two most common JSON mistakes — comments and trailing commas, neither of which is valid JSON:

```json
// ✗ invalid
{ "checks": [ { "name": "c1", "check_type": "http", "target": "https://x", } ] }
// ✓ valid
{ "checks": [ { "name": "c1", "check_type": "http", "target": "https://x" } ] }
```

______________________________________________________________________

## Security

An export carries every secret its checks hold: database connection strings and their passwords, tokens in targets, and synthetic scripts. The file holds them in plaintext. On the server, an import's entries wait in its job encrypted, as the checks themselves are stored:

```json
{ "name": "database_check", "connection_string": "mysql://dbuser:secretpassword@db.example.com:3306/appdb" }
```

- **Secrets:** a password kept as a [secret](secrets.md) is exported as its reference, `{{secret:name}}`, never as its value. Make a secret of that name before importing onto another server.
- **Headers and bodies** hold credentials more often than not, so an export leaves out each value but one that is only a reference to a secret, and names it in `left_out`. Importing over the check it came from keeps what that check has, unless the entry changes the scheme, host or port of its `target`, its `connect_to`, the agents it runs on, or turns `verify_ssl` off. A kept credential goes nowhere new, so such an entry is refused until it gives the value, or clears it with `null`, whether or not it says what was left out. A value written into the entry is used in place of the one kept, and a new check is refused until every value is written in. To export them in plain text, choose **Download them too**, or send `with_credentials=true`.
- **Secure storage:** keep exports in encrypted locations; use git-crypt/git-secret for version control; never commit unencrypted files to public repos.
- **Credential scrubbing:** before sharing, replace passwords with placeholders — `sed -i 's/password:[^@]*/password:****/g' export.json`.
- **Access control:** restrict import/export to admins; keep dev/staging/prod on separate agents so their secrets stay separate.
- **Audit:** import/export operations are logged; review periodically for unusual bulk operations.

The upload form is session-authenticated and refuses cross-site requests, so it is driven from the browser rather than scripted with `curl`/`wget`.

______________________________________________________________________

## Bulk edits with jq

An exported file is plain JSON, so `jq` makes bulk edits easy before re-importing it through the **Import / Export** panel:

```bash
jq '.checks[].interval = 120' export.json > slower.json                 # change every interval
jq '.checks |= map(select(.tags // [] | index("production")))' \           # keep only prod checks
   export.json > prod.json
jq '.checks[].interval = (.checks[].interval * 2)' prod.json > dev.json  # derive a dev variant
jq . export.json                                                        # validate JSON
sed -i 's/password:[^@]*/password:****/g' export.json                   # scrub credentials
```

______________________________________________________________________

## Common workflows

### Back up an agent's configuration

1. Agents → **Import / Export** on the target agent → **Download JSON**.
1. Save it somewhere safe (e.g. `~/luxswirl-backups/prod-web-01-backup-20250111.json`) and commit to git:
   ```bash
   cd ~/luxswirl-backups
   git add prod-web-01-backup-20250111.json
   git commit -m "Backup before migrating to new check intervals"
   ```

Always back up before any bulk operation (Replace import, bulk delete); include a date in the filename and what changed in the commit message.

### Migrate checks between agents

1. Export the **source** agent (e.g. staging) → `staging-checks.json`.
1. Edit targets for the destination — replace staging URLs with production (`https://staging-api.example.com` → `https://api.example.com`).
1. On the **destination** agent (production), select **Merge** mode (to preserve existing checks) and upload the file.
1. Review created/skipped counts and confirm on the Dashboard that the checks are running.

### Create reusable templates

1. Configure one agent perfectly (HTTP, database, DNS, …) and test the checks.
1. Export it to a templates directory:
   ```
   templates/
   ├── web-app-standard.json      # HTTP, DNS, TCP
   ├── database-monitoring.json   # MySQL, Postgres
   └── api-gateway.json           # JSON, latency
   ```
1. For each new agent, **Merge**-import the template, then customize targets/intervals per agent.

### Bulk-update configuration

1. Export the agent's checks → `before.json`.
1. Modify with `jq` (or find/replace): `jq '.checks[].interval = 120' before.json > after.json`; `diff before.json after.json` to review.
1. Import `after.json` in **Replace** mode so existing checks pick up the new values.
1. Verify on the Dashboard.

### Promote across environments (dev → staging → prod)

1. Develop and test checks on a dev agent; export when stable.
1. Adjust targets for staging, **Merge**-import to the staging agent, and test for ~24 hours.
1. Adjust targets for production, **Merge**-import to the production agent, and monitor alerts.

```json
// dev      → "target": "http://localhost:8000/health"
// staging  → "target": "https://staging-api.example.com/health"
// prod     → "target": "https://api.example.com/health"
```

______________________________________________________________________

## Quick reference

```
File structure                       Import modes
{                                    Merge   → create new, skip existing
  "agent_id": "string",              Replace → create new, update existing
  "agent_hostname": "string",
  "total_checks": 0,                 Required: name, check_type, target
  "checks": [ { ...check fields } ]  Defaults: interval 60, timeout 5,
}                                              retry_attempts 2, enabled true
```

```bash
jq . export.json                                                    # validate
jq '.checks |= map(select(.tags // [] | index("production")))' export.json   # filter by tag
jq '.checks[].interval = 120' export.json                           # modify intervals
sed -i 's/password:[^@]*/password:****/g' export.json               # scrub credentials
```

______________________________________________________________________

## Related

- [Checks](checks.md) — the fields you're importing/exporting, and per-type configuration
- [Agents](agents.md) — where the Import/Export action lives
- [Dashboard](dashboard.md) — confirming imported checks are running
