# LuxSwirl Database Schema

This document describes the PostgreSQL/TimescaleDB database schema for LuxSwirl.

The schema is **owned by Alembic** — the baseline `apps/backend/alembic/versions/000_initial_schema.py` plus the revisions after it are the authoritative definition (revision 049 gives a database made by 1.0.21, whose baseline differed, the defaults and constraint names of every other), and `alembic upgrade head` runs once at each deploy, in a one-off container of the new server image, before the server starts on it. The ORM models in `apps/backend/app/models/*_model.py` mirror it. The only thing created at runtime (by `app/db/database.py::init_db`) is TimescaleDB-specific state: hypertables, compression, retention policies, and continuous aggregates.

Migrations run with the server's field-encryption key: `SECURITY__FIELD_ENCRYPTION_KEY` is a required setting, read by `alembic/env.py` as by the server, so a revision that reads or writes an encrypted column (`checks.check_config`, `maintenance_jobs.params`) sees what the server sees. Revision `609ddde70f0b` applies the closed-set fix-up of `c24bfe691550` to the check configs that revision could not read without the key, and refuses to run with no key while any config is encrypted.

`alembic/env.py` runs each revision in a transaction of its own (`transaction_per_migration`), through `app/db/migration_locks.py`, since the server of the release before answers meanwhile: a lock kept into the next revision, on another table, deadlocks with a request that takes the two the other way round. A statement waits 2 s for a lock; past it, or when PostgreSQL ends the revision over a deadlock, the revision is undone, the requests behind it go on, and it is run again, for up to 5 minutes from the revision's own first miss. A step counted from where the database is (`upgrade +1`, `downgrade -1`) is the exception: it is tried once, so one that meets a table in use fails after those 2 s, with nothing done, and is to be run again. That wait is longer than PostgreSQL's `deadlock_timeout` (1 s), so an autovacuum that is in the way is ended for it. Two runs at once take turns, by an advisory lock the first holds to its end; the second waits 5 minutes for it at most. What only the database's superuser can do (TimescaleDB's update, which ends every other session, and the server's role) comes before the revisions, under the same lock, in a turn of its own, and the encryption key before that (`FieldEncryptionCoreService.require_readable_before_preparing`): a key that is not this database's leaves the role, the owners, the extension and the running sessions as they were. The superuser reads the stored values for it with `COPY`, as `pg_dump` does, since a `SELECT` on a table the server's role owns could run that role's code with every right. For the same reason each session of the superuser finds PostgreSQL's own functions and operators alone, from its first statement on (`one_off_connection(as_superuser=True)`): that role may make others in LuxSwirl's schema. The whole upgrade is not one transaction: its locks would pile up on the tables every request uses until its end, and a revision in an `autocommit_block()` commits what came before it anyway. A relative step of more than one (`downgrade -2`) is refused: a run counts it from where the database is, and one tried again after its first revision would go too far. A command that only reads (`current`, `history`, `check`) takes its turn too, and needs no encryption key. So a run that fails leaves the revisions before it done, says so last of all, and the next goes on from there. One that did no migration says that instead. A typed command ends with exit status 3 when it did none and 4 when it did some, by which `setup.sh` tells the two apart, and an upgrade with 6 when it did all that comes before the revisions and then found the database at a revision of a newer release (`SchemaRevisionCoreService.is_ahead`, as the server judges at its start), from which `backup.sh restore` goes on; any other status leaves that open. A migration counts once its commit has returned, and a statement of an `autocommit_block()` once it has ended, unless it is a `SELECT`. When the connection is lost at a commit nobody can know, and a run that did none before it ends with 5; every other status is of a run that ended before it could say. A revision that changes several tables a request also uses (049) does it in `autocommit_block()`, each change checked first, so that it holds one table at a time and may be run again from any point.

## Overview

LuxSwirl uses **TimescaleDB** (PostgreSQL extension) for time-series storage. The relevant tables fall into two groups:

- **Dimension tables**: `agents`, `checks` (metadata, regular PostgreSQL tables)
- **Fact tables (hypertables)**: `check_results`, `agent_metrics`, `check_artifacts` (time-series data)

All primary keys are **UUIDs** (`sa.Uuid`), not auto-incrementing integers. Hypertables use a **composite PK** of `(id, <time column>)` because TimescaleDB requires the partitioning column to be part of every unique constraint. Foreign keys (`agent_id`, `check_id`, etc.) are UUIDs.

## Schema

### agents

Stores agent metadata, health/resource telemetry from heartbeats, per-agent config overrides, and the approval workflow. Defined by the `Agent` model (`agent_model.py`); roughly 50 columns.

| Column                                                                                                                                             | Type                                  | Notes                                                                                                   |
| -------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| id                                                                                                                                                 | UUID PK                               | UUID primary key (default `uuid4`)                                                                      |
| agent_name                                                                                                                                         | VARCHAR(255) UNIQUE, NULL             | Friendly editable name; NULL until set during approval                                                  |
| agent_run_id                                                                                                                                       | VARCHAR(255), NULL                    | Current run ID (UUID), changes on restart                                                               |
| first_seen                                                                                                                                         | TIMESTAMPTZ                           | When agent was first seen (`server_default NOW()`)                                                      |
| last_seen                                                                                                                                          | TIMESTAMPTZ                           | When agent last reported (`server_default NOW()`)                                                       |
| hostname                                                                                                                                           | VARCHAR(255), NULL                    | Agent hostname                                                                                          |
| ip_address                                                                                                                                         | VARCHAR(45), NULL                     | Agent IP address (IPv6-capable length)                                                                  |
| version                                                                                                                                            | VARCHAR(50), NULL                     | Agent version                                                                                           |
| tags                                                                                                                                               | VARCHAR(1000), NULL                   | Comma-separated tags for grouping/filtering                                                             |
| status                                                                                                                                             | VARCHAR(20), NULL                     | online / degraded / offline / unknown (`server_default 'unknown'`)                                      |
| uptime_seconds                                                                                                                                     | INT, NULL                             | Uptime from last heartbeat                                                                              |
| checks_total / checks_active                                                                                                                       | INT, NULL                             | Configured / currently-running check counts                                                             |
| checks_executed_total / checks_succeeded_total / checks_failed_total                                                                               | INT, NULL                             | Lifetime execution counters                                                                             |
| cpu_percent                                                                                                                                        | FLOAT, NULL                           | CPU usage percentage (last heartbeat)                                                                   |
| memory_mb                                                                                                                                          | INT, NULL                             | Memory usage in MB                                                                                      |
| queue_depth                                                                                                                                        | INT, NULL                             | Current result queue depth                                                                              |
| last_error                                                                                                                                         | VARCHAR(1000), NULL                   | Last error message                                                                                      |
| server_unreachable_count                                                                                                                           | INT, NULL                             | Failed server-connection attempts                                                                       |
| stored_reports_count                                                                                                                               | INT, NULL                             | Stored reports waiting to send                                                                          |
| stored_reports_oldest_timestamp                                                                                                                    | FLOAT, NULL                           | Timestamp of oldest stored report                                                                       |
| dead_letter_count                                                                                                                                  | INT, NULL                             | Report batches the agent dead-lettered: the server refused them as invalid (its 400/422 error envelope) |
| clock_ahead_seconds                                                                                                                                | BIGINT, NULL                          | Lead of the agent's clock when its state last changed: none OK, past 300 s REFUSING, else FAST          |
| clock_ahead_at                                                                                                                                     | TIMESTAMPTZ, NULL                     | When that state change was recorded; NULL while the agent's clock is OK                                 |
| clock_behind_seconds                                                                                                                               | BIGINT, NULL                          | How far behind the server's the agent's clock runs; NULL when it is not                                 |
| future_refused_count                                                                                                                               | BIGINT, NOT NULL, default 0           | Results refused as stamped more than 5 minutes ahead of the server (a total)                            |
| future_refused_since                                                                                                                               | TIMESTAMPTZ, NULL                     | First loss of the current episode (after a day with none)                                               |
| last_future_refusal_at                                                                                                                             | TIMESTAMPTZ, NULL                     | When a result was last refused as stamped ahead; shown for 24 h                                         |
| open_file_descriptors / fd_limit_soft / fd_usage_percent                                                                                           | INT/INT/FLOAT, NULL                   | FD-leak detection                                                                                       |
| subprocess_count                                                                                                                                   | INT, NULL                             | Number of child subprocesses                                                                            |
| server_watch                                                                                                                                       | JSON, NULL                            | How the agent watches this server, and how its last messages went (migration 056)                       |
| config_version                                                                                                                                     | VARCHAR(50), NULL                     | Last known config version from agent                                                                    |
| checks_updated_at                                                                                                                                  | TIMESTAMPTZ, NULL                     | When checks were last modified (config-change detection)                                                |
| heartbeat_interval / check_sync_interval                                                                                                           | INT, NULL                             | Per-agent interval overrides (NULL = global default)                                                    |
| report_interval / report_batch_size / report_max_files_per_batch / report_process_interval / report_max_queue_size / report_backpressure_threshold | INT/FLOAT, NULL                       | Reporter config overrides (NULL = global default)                                                       |
| max_concurrent_checks / watchdog_interval / watchdog_stall_threshold                                                                               | INT, NULL                             | Performance tuning overrides (NULL = global default)                                                    |
| log_level                                                                                                                                          | VARCHAR(20), NULL                     | Per-agent log level (NULL = global default)                                                             |
| depends_on_check_id                                                                                                                                | UUID, NULL                            | FK checks.id, ON DELETE SET NULL: the check whose outage holds this agent's offline alert               |
| approval_status                                                                                                                                    | VARCHAR(20)                           | pending / active / paused / disabled / archived / rejected (`server_default 'pending'`)                 |
| api_key_hash                                                                                                                                       | VARCHAR(255), NULL                    | Bcrypt hash of agent API key (NULL until approved)                                                      |
| api_key_created_at / api_key_last_used                                                                                                             | TIMESTAMPTZ, NULL                     | API-key lifecycle timestamps                                                                            |
| approved_at / approved_by                                                                                                                          | TIMESTAMPTZ / VARCHAR(255), NULL      | Approval audit                                                                                          |
| status_reason / status_changed_at / status_changed_by                                                                                              | VARCHAR / TIMESTAMPTZ / VARCHAR, NULL | Status-change audit                                                                                     |
| created_at / updated_at                                                                                                                            | TIMESTAMPTZ                           | Row timestamps (from `UUIDBaseModel`)                                                                   |

**Indexes**: `idx_agents_agent_name` on `agent_name`, `idx_agents_last_seen` on `last_seen`, `idx_agents_depends_on_check_id` on `depends_on_check_id`, plus the unique `ix_agents_agent_name`.

### checks

Stores health-check definitions. Defined by the `Check` model (`check_model.py`). Sensitive fields (`target`, `check_config`, `connection_string_encrypted`) are **encrypted at rest** via the custom `EncryptedString` / `EncryptedJSON` column types.

| Column                             | Type                        | Notes                                                                                                                                                                                                                                              |
| ---------------------------------- | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id                                 | UUID PK                     | UUID primary key                                                                                                                                                                                                                                   |
| agent_id                           | UUID FK → agents.id         | `ON DELETE CASCADE`                                                                                                                                                                                                                                |
| depends_on_check_id                | UUID FK → checks.id, NULL   | Parent check; notifications suppressed when it, or one above it, is down (`ON DELETE SET NULL`, after a delete moved its dependents up)                                                                                                            |
| display_name                       | VARCHAR(255)                | Friendly editable display name                                                                                                                                                                                                                     |
| check_type                         | VARCHAR(50)                 | ping / http / tcp / json / etc.                                                                                                                                                                                                                    |
| ran_synthetic                      | BOOLEAN                     | Set once the check is synthetic, never cleared (`server_default 'false'`); migration 021 also set it for a check with a stored result whose metrics have a top-level `synthetic` key or whose error starts as the agent writes a synthetic failure |
| target                             | EncryptedString(1000)       | Target URL/host/IP — **encrypted at rest**                                                                                                                                                                                                         |
| interval_seconds / timeout_seconds | INT, NULL                   | Optional scheduling config                                                                                                                                                                                                                         |
| description                        | VARCHAR(1000), NULL         | Human-readable description                                                                                                                                                                                                                         |
| check_config                       | EncryptedJSON, NULL         | Check-type-specific config — **encrypted at rest** (may hold API keys/tokens)                                                                                                                                                                      |
| retry_attempts                     | INT, NULL                   | Retries before marking failed (`server_default '2'`)                                                                                                                                                                                               |
| retry_interval_seconds             | INT                         | Retry interval (`server_default '30'`)                                                                                                                                                                                                             |
| resend_notification_after          | INT, NULL                   | Failures in a row since the last notification before a resend                                                                                                                                                                                      |
| latency_warn_ms, latency_fail_ms   | INT, NULL                   | Latency past which the check is degraded, and past which a run fails                                                                                                                                                                               |
| tags                               | ARRAY(String), NULL         | Tags for organizing/filtering                                                                                                                                                                                                                      |
| enabled                            | BOOLEAN                     | Whether check is enabled (`server_default 'true'`)                                                                                                                                                                                                 |
| assignment_mode                    | VARCHAR(20)                 | manual / replicate / distribute (`server_default 'manual'`)                                                                                                                                                                                        |
| agent_selector                     | JSON, NULL                  | Selector for replicate/distribute modes (`{tags: [...]}` or `{agent_ids: [...]}`)                                                                                                                                                                  |
| script_code                        | TEXT, NULL                  | Playwright async Python for synthetic checks                                                                                                                                                                                                       |
| connection_string_encrypted        | EncryptedString(1000), NULL | DB connection string — **encrypted at rest**                                                                                                                                                                                                       |
| created_at / updated_at            | TIMESTAMPTZ                 | Row timestamps                                                                                                                                                                                                                                     |

**Indexes**: `idx_checks_agent_id` on `agent_id`, `idx_checks_type` on `check_type`, `idx_checks_depends_on_check_id` on `depends_on_check_id`.

Note: there is no unique constraint on `(agent_id, display_name)` — checks are identified by their UUID `id`.

### shared_scripts

Synthetic scripts that several checks run (`shared_script_model.py`): `name` (VARCHAR(64), unique, never changed), `script_code` (TEXT), `description`, `created_by`, `updated_by`. A check runs one through `checks.script_id` (`ON DELETE RESTRICT`), set with the `script_ref` its `check_config` holds.

### stored_secrets

A credential checks refer to by name (`stored_secret_model.py`). `value` is encrypted at rest. `stored_secret_agents` (`secret_id`, `agent_id`) lists the agents it may be given to, and `check_secrets` (`check_id`, `secret_id`, `by_admin`) the checks whose use of it was judged: a reference with no row there is given nothing. A secret with a row there cannot be deleted (`ON DELETE RESTRICT`).

| Column                                               | Type                   | Notes                                        |
| ---------------------------------------------------- | ---------------------- | -------------------------------------------- |
| id                                                   | UUID, PK               |                                              |
| name                                                 | VARCHAR(64), UNIQUE    | Never changed                                |
| value                                                | EncryptedString(24000) | **Encrypted at rest**                        |
| value_set_at                                         | TIMESTAMPTZ            |                                              |
| origins                                              | VARCHAR[]              | Each scheme, host and port it may be sent to |
| allow_unverified_tls, allow_scripts, editors_may_use | BOOLEAN                | All off by default                           |
| description, created_by, updated_by                  | VARCHAR, NULL          |                                              |

### check_results (TimescaleDB Hypertable)

Stores time-series check results. Defined by the `CheckResult` model (`check_result_model.py`). Partitioned by `timestamp` into 1-day chunks.

The UUID `id` is **generated by the agent** before execution (idempotent ingestion). The PK is **composite `(id, timestamp)`** — required because `timestamp` is the hypertable partition key.

| Column                | Type                | Notes                                                                                                                                                       |
| --------------------- | ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id                    | UUID                | Result UUID (agent-generated); part of composite PK                                                                                                         |
| timestamp             | TIMESTAMPTZ         | When the check executed; partition key, part of composite PK                                                                                                |
| agent_id              | UUID FK → agents.id | `ON DELETE CASCADE`                                                                                                                                         |
| check_id              | UUID FK → checks.id | `ON DELETE CASCADE`                                                                                                                                         |
| success               | BOOLEAN             | Whether the check succeeded                                                                                                                                 |
| latency_ms            | FLOAT, NULL         | Check latency in ms (`CHECK latency_ms >= 0`)                                                                                                               |
| error                 | TEXT, NULL          | Error message if failed                                                                                                                                     |
| error_type            | VARCHAR(100), NULL  | Its broad category (`CheckErrorType`), for older releases                                                                                                   |
| error_kind            | VARCHAR(100), NULL  | The failure's kind, the one to read (`CheckFailureKind`)                                                                                                    |
| http_status_code      | INT, NULL           | HTTP status code (HTTP and JSON checks)                                                                                                                     |
| http_response_time_ms | FLOAT, NULL         | HTTP response time in ms                                                                                                                                    |
| metrics               | TEXT, NULL          | Additional metrics as a JSON string; for a heartbeat's missed call, when the call was due (`heartbeat.due_at`)                                              |
| response_data         | TEXT, NULL          | The first 4 KB of a failed http or json answer, for a check with `keep_failed_answer` on, or the last 4 KB a heartbeat's job sent as it failed; unencrypted |

**Constraint**: `ck_latency_non_negative` (`latency_ms >= 0`).

**Indexes**:

- `idx_check_results_timestamp` on `timestamp`
- `idx_check_results_agent_timestamp` on `(agent_id, timestamp)`
- `idx_check_results_check_timestamp` on `(check_id, timestamp)`
- `idx_check_results_agent_check_timestamp` on `(agent_id, check_id, timestamp)`
- `idx_check_results_success` on `success`
- `idx_check_results_id` on `id` — lets other tables reference a result by `id` alone

Note: `notification_logs` and `check_artifacts` reference a result via `(check_result_id, check_result_timestamp)` **without** a foreign key: a foreign key into a compressed hypertable is not supported.

### Other tables

The baseline migration also defines `users` and `sessions` (auth), `alerts`, `alert_check_mappings` (a specific alert's checks, and for a global alert only what is particular to one check: switched off or snoozed), `alert_notification_mappings`, `notification_providers`, `notification_logs` (alerting), `agent_metrics` (time-series agent health), `check_artifacts` (synthetic-check screenshots and traces; the content type is closed to the PNG and zip the agent uploads, because the console serves an artifact inline with it), `jobs` / `job_configurations` / `job_executions` (background jobs), `registration_keys`, `agent_check_assignments`, `status_pages`, and `settings`. All use UUID PKs; the hypertables (`agent_metrics`, `check_artifacts`) use a composite PK with their time column. `notification_logs` is a plain table (UUID PK `id`), never compressed: its rows are updated as their delivery goes (the notification outbox, `docs/architecture/agent-architecture.md`).

`alert_holds` (migration 030, PK `alert_id, check_id`) names the checks that were already down, or slow, when a global alert came to cover them at the upgrade: the alert tells nothing of that outage. Only a check the alert watched then has one: enabled, run by an active agent, and matching its filters. A silence alert (`no_data`, `agent_offline`) has one for every such check it came to cover, and passes over a silence that began before `held_since`. On a status or latency alert `held_since` follows the outage from failed result to failed result (`AlertHoldCoreService`), and the hold is deleted, and the outage told of, when a failed result does not go on that outage: a good result was stored since, whether or not the alert evaluated it, its agent was not failing the check then, or the agent had no result for more than an hour past its silence threshold. It is deleted without a word when the check is up. The silence pass, each minute, deletes every hold whose alert no longer watches its check: the alert or the check disabled, the pair switched off, the check outside the filters, or no active agent to run it.

`maintenance_windows` (migration 037) says when each window is open and what it covers, with the checks and agents it names in `maintenance_window_checks` and `maintenance_window_agents`, which cascade with either side. `maintenance_holds` keeps each notification a window held: its alert, its check or agent (for a check, the agent the window covers it through, when that one alone is covered), the window and its name, `since` when what it held was measured, `uncovered_at` when it was first seen that no window holds it any longer, and `released_at`, NULL until the subject is judged again. It is not a notification row, so that nothing reads the outage as told. The alert decision worker looks every 5 seconds for holds about checks that no window holds any longer and, once the results measured inside are in (the agents' report interval and 20 seconds; up to 5 minutes for an agent not heard since), judges each check's newest result again; the silence pass ends those of the silence alerts. Released ones are deleted with the notification logs. `notification_logs.held_by` names the window that put off a row decided before it opened.

`outage_acknowledgements` (migration 050) holds who said that they are on an outage, and when. An outage is no row, so each names a failure of it (`check_id`, `failed_at`) and belongs to the outage that holds that failure. They go with their check.

`platform_problems` (migration 042) keeps each problem of LuxSwirl's own, one row an episode: its `kind` and subject, what is wrong in words, `began_at`, `opened_at` once it lasted long enough to be told of, `clear_since` while it is gone but may come back, and `ended_at`. A partial unique index holds one row at a time for each kind and subject that is not over. `marker` names what must stay as it is for a queue to be stuck (its oldest row). The scheduler job `watch_platform` writes it each minute and deletes a row 90 days after its end. `notification_logs.platform_problem_id` names the problem a notification is about, a subject beside `check_id` and `agent_id`; its rows are kept while the problem goes on.

`outside_watches` (migration 043) holds at most one row: the address told that the server is alive (`url`, encrypted), how often it is called, how the last call went, and `held_back`, why it is not called now.

`heartbeat_groups` (migration 055) holds each key that the jobs of many hosts share: its SHA-256 (`key_hash`, unique, what a call is looked up by) and itself (`key`, encrypted), both NULL once revoked; what a heartbeat it makes starts with (`defaults`, one validated JSON object, so that a new setting of a heartbeat needs no column here); and how many it may hold (`max_heartbeats`). `heartbeat_group_members` (PK `check_id`) puts a heartbeat in one: `called_as` is its name in the address, one of a kind in the group and apart from the check's own name, `made_from` the address its first call came from, and `told_at` when the news of it went out. A row goes with its heartbeat or its group, and a group's end leaves the heartbeats. A call holds the group FOR KEY SHARE, and one that makes a heartbeat FOR NO KEY UPDATE, so first calls at once make one and none passes the limit; a change of the key takes FOR UPDATE.

`accepted_findings` (migration 045) holds one row at most for each kind of finding of the Alerting page that an editor accepted: who, when, and, for checks no alert covers, which checks.

`summary_reports` (migration 054) holds each report by email: which checks it is about, when it goes out, through which provider, and `next_due_at`, the one moment it waits for. `summary_report_sends` holds each one made: `content`, what it says as a viewer reads it, and its way to the mail server (`status`, `attempts`, `next_attempt_at`, `lease_expires_at`), by the notifications' rules but apart from their log, so that nothing takes a report for an alert somebody was told of. A partial unique index on (`report_id`, `due_at`) keeps one for each moment it was due. The scheduler job `send_summary_reports` makes and sends them each minute, and the newest 26 of each report are kept.

Two small tables hold the results awaiting their alert decisions (migration 022). `alert_decision_queue` (PK `check_id, result_timestamp`, a result's key in `check_results`) holds each stored result an enabled alert evaluates, written by the report that stored it; `alert_decision_cursors` (PK `check_id`) holds `decided_through`, the timestamp of the newest decided result of an agent that runs the check. The alert decision worker removes exactly the entries it takes and moves the cursor in the same transaction. A queued result is stale, and dropped undecided, when it is no newer than the cursor (a check one agent runs at a time) or than its own agent's newest stored result that is not queued (a replicate check, whose agents are each decided in their own order, and an agent that does not run the check now). Of the results an agent could not send when they were due, only each check's newest is queued, with `late_from`, the oldest of them (migration 035): it is dropped undecided once a newer result is stored. `agent_id` names the agent whose other results an entry waits for, and `agent_backlogs` (PK `agent_id`) holds what that agent last said: `since` when more is to follow, `more_until` how long its results wait for it, and `late_until` how long its newest late result waits for a newer one. Both cascade with their check, and a check no enabled alert evaluates has its queue dropped at the worker's next pass. The worker lists the checks with queued results by walking the primary key (a recursive skip over `check_id`, then each one's oldest `result_timestamp`), so a pass costs one index probe per queued check whatever the backlog; no other index is needed. The migration starts each existing check's cursor at its newest stored result (one probe of `check_results`' unique `(check_id, timestamp)` index per check; a check with no results has no cursor), so no result stored before the upgrade is decided again, while one an agent buffered during the upgrade is.

`check_runs` holds each run of a check someone asked for (`CheckRunCoreService`): the agent it is for, the saved check it is of (NULL for one not saved), who asked and with which API token (NULL from the web), and its answer. `body` (a check not saved, as the agent runs it; a saved one is read again as its agent takes the run) and `result` are encrypted, since either can hold a credential; `keeps_answer` says whether the check, as handed over, keeps the start of a failed answer, and no other run's `result` holds one; the body is cleared in the statement that hands it to the agent, or when nobody took it in time. The scheduler's `cleanup_check_runs` clears those every five minutes, and deletes a run an hour after it ended. It cascades with its agent, its check, its user and its token.

`latest_pass_artifacts` holds what the browser recorded in each synthetic check's newest passing run; `check_artifacts` holds a failed run's (`ArtifactCoreService._keep`). Every passing run writes here and deletes what the one before it wrote, so the space is used again, which a delete from a hypertable's daily, compressed chunks would not give. `run_passed` is NULL while the run's result is not stored, and is settled at the check's next upload: a run that passed is held to the rule, and one that failed stays until the retention. `agent_id` is the agent that sent it, as its key says: of the undecided ones an agent keeps at most 1,000 a check (`MAX_UNDECIDED`), its own oldest going first, so an agent whose results never come fills no more and touches no other agent's. Uploads for one check take an advisory lock (`ArtifactCRUD.hold_latest_pass`), which no report takes. It cascades with its check.

`agent_runs` (migration 048, PK `agent_id, run_id`, cascading with its agent) holds an agent's newest 200 runs: when each started, and whether it is `running`, `stopped`, went `silent` or ended nobody knows how. The first heartbeat of a run writes it, ending the one before, and so does the heartbeat that says the agent is stopping; an ordinary one runs no statement (`record_run`, `app/services/core/_agent_heartbeat.py`). A run stays `running` while its agent is silent: whether it went silent is judged as it is read (`AgentRunCoreService`). Each action that holds an agent out ends its run, as `silent` when it had gone silent already, else as `unknown` (`hold_run`); the first heartbeat after its status changed records the same run as `running` again. Each start of the server settles what an older one heard after the migration (`AgentRunCoreService.settle_at_start`).

`heartbeat_calls` and `heartbeat_runs` (migration 053, each cascading with its check) hold what a heartbeat's job said (`HeartbeatActivityCoreService`). A call has its kind, exit status, source address, client and the masked end of its text, unencrypted; each call drops what is past the newest 1,000 calls and the newest 1 MiB of texts of its heartbeat. A run is opened by a start and ended by the call with its `run_id`, or, for one without, the next end without one; `ends_by` is when it passes the limit, on a partial index the minute job reads, and `overran_at` when it was told of. The newest 1,000 are kept.

`refused_future_results` (migration 026, PK `agent_id, result_id`, cascading with its agent, indexed on `refused_at`) holds the id of each result a report refused as stamped more than five minutes ahead (the result's own `result_id`, or one derived from its check and timestamp when it has none). A report inserts its refused ids with ON CONFLICT DO NOTHING and adds to the agent's `future_refused_count` only the ids it actually inserted, so a report sent again counts its lost results no second time. The job purge deletes ids refused more than 24 hours ago, the window the lost-results badge is shown for.

## TimescaleDB Features

All TimescaleDB runtime setup lives in `app/db/database.py::init_db` and is idempotent (`if_not_exists => TRUE`; an aggregate's refresh policy is added only where it has none). Each step runs in a savepoint of its own: one the database refuses (a lock not free within 5 seconds; TimescaleDB's Apache edition has no compression, retention policies or continuous aggregates) is logged as `TimescaleDB setup step failed` and left out, the others stay, and the next start tries it again. The server starts without the extension too and stores results, but the pages that show uptime, the dashboard among them, read `check_results_hourly` and fail without it: the log then says `check_results_hourly is missing` at each start.

A start converts empty tables alone. One that took rows before (the database got the extension late, or the first start met a lock) is refused there, since nobody is answered while it is converted, and the start logs an ERROR that names what does it. That is `alembic upgrade head`, once the revisions are done and also where there are none to do (`HypertableCoreService`, called by `convert_tables` in `alembic/env.py`):

- **Who and when:** as the role that migrates, in the run's turn, so that no other run's update of TimescaleDB ends it. Only an upgrade that leaves the database at the newest revision converts, and a database without the extension, or with every table converted or empty, is left alone.
- **Locks:** it takes all it needs before it begins, the referenced tables first (`checks`, `agents`), each wait 0.5 to 1.5 s, and tries again for up to 5 minutes. Then the run fails and names the table, which is as it was.
- **Time:** a statement has no limit there (`migrate_data`). Each table is one transaction, and `client_connection_check_interval` has PostgreSQL end it within seconds of its client, so one that is cut off leaves a plain table with all its rows, in which the running server goes on storing.
- **After it:** the server makes the aggregates and policies as it starts. The run says that one which runs has to be restarted, and `setup.sh` does that.

### Hypertables

| Hypertable      | Time column | Chunk interval |
| --------------- | ----------- | -------------- |
| check_results   | timestamp   | 1 day          |
| agent_metrics   | timestamp   | 1 day          |
| check_artifacts | created_at  | 1 day          |

```sql
SELECT create_hypertable(
    'check_results',
    'timestamp',
    if_not_exists => TRUE,
    chunk_time_interval => INTERVAL '1 day'
);
```

### Continuous Aggregates

Three continuous aggregates roll up `check_results` at increasing granularity.

**check_results_5min** (refreshed every 5 minutes):

- `bucket` — 5-minute time bucket
- `agent_id`, `check_id` — grouping dimensions
- `total_checks`, `successful_checks`
- `avg_latency_ms`, `min_latency_ms`, `max_latency_ms`
- `p50_latency_ms`, `p95_latency_ms`, `p99_latency_ms` (percentiles)

**check_results_hourly** (refreshed hourly, retained 365 days): grouped by `check_id` + hourly `bucket`; `check_count`, `avg/min/max_latency`, `success_rate`, `last_check_time`.

**check_results_daily** (refreshed daily, retained 1825 days / 5 years): grouped by `check_id` + daily `bucket`; `check_count`, `uptime_percent`, `avg/min/max_latency`, `failure_count`, `last_check_time`.

**What a refresh covers.** A refresh deletes every bucket whose results are gone, and the hourly and daily aggregates outlive the results, so neither is ever refreshed past the point where the results are whole (`AggregateRefreshCoreService`): no earlier than the retention in force keeps them, than any earlier retention kept them (recorded in the `settings` row `database.results_dropped_before`, which is not listed as a setting), and than the oldest results there are. Both refresh policies are fitted to that at each start, each maintenance cycle and each change of `database.retention_days` (at most 7 days back for the hourly one, 30 for the daily one); a changed retention first runs six hours later, once every refresh judged by the old one has ended. The maintenance cycle refreshes the rest, so a late result is counted while the results around it are kept. `check_results_5min` is refreshed whole and holds what the results hold. Never refresh the hourly or daily aggregate by hand with a `NULL` start: that deletes its history.

An hour that has results and no hourly row (dropped by an hourly retention once set below 90 days) is rebuilt at start and by the maintenance cycle (the scheduler job `database_maintenance`); until then uptime reads those hours from the results.

### Retention Policies

| Table                | Retention                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| check_results        | **90 days** (`database.retention_days`; a new install starts at `SERVER__DEFAULT_RETENTION_DAYS`)                                                                                                                                                                                                                                                                                                                                                                                                             |
| agent_metrics        | 30 days                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| notification_logs    | **90 days** by `sent_at` (`database.notification_logs_retention_days`; 0 keeps all), deleted by the `cleanup_notification_logs` scheduler job, not a TimescaleDB policy; of what a live outage, threshold or silence alert last said of a check or agent that still exists, each provider's newest row and its newest that reached somebody are kept, so an outage longer than the retention still ends with its recovery; every row about a problem of LuxSwirl's own is kept until 30 days after it is over |
| check_artifacts      | **30 days** (`database.artifacts_retention_days`, which the policy follows); `latest_pass_artifacts` too, by the `cleanup_check_artifacts` job                                                                                                                                                                                                                                                                                                                                                                |
| check_results_hourly | 365 days (`database.hourly_aggregate_retention_days`, at least 90: the uptime window)                                                                                                                                                                                                                                                                                                                                                                                                                         |
| check_results_daily  | 1825 days (5 years; `database.daily_aggregate_retention_days`)                                                                                                                                                                                                                                                                                                                                                                                                                                                |

A saved or reset `database.retention_days` moves the `check_results` policy with it. Where an earlier release left the two apart (it took the policy from `SERVER__DEFAULT_RETENTION_DAYS` and stored the setting as 90 whatever that said), a start that finds the setting still at 90 stores the policy's days in it, once, and logs it, outside the setting's range (7–3650) too, where only a value within it can be saved. A start never moves that policy, so it deletes no result. A setting that holds any other value stays.

```sql
-- retention_days defaults to 90
SELECT add_retention_policy('check_results', INTERVAL '90 days', if_not_exists => TRUE);
```

### Locks of the policies

A retention policy takes an `ACCESS EXCLUSIVE` lock on `checks` and `agents`, which the chunks refer to, and on each chunk it drops; a compression policy takes one on the chunk it compresses. A backup (`pg_dump`) keeps each from its lock until it ends, and whoever reads the table meanwhile queues behind the policy. So each gives up after 2 seconds and tries again later: retention after 5 minutes, then 10 more, 15 more and so on, compression after an hour, then two. A refresh policy shuts no reader out.

TimescaleDB has no setting for that wait. Its workers sign in as the role that owns the policy, so the server gives its own role `lock_timeout = '2s'` in its database at each start (`bound_job_lock_waits`, `app/db/database.py`). Its own connections and the migrations' set `lock_timeout` themselves, so the role's value reaches neither. Somebody who signs in to that database as the server's role gets it: `SET lock_timeout = 0` lifts it for a session. `VACUUM FULL` (the scheduler job `full_vacuum`) waits as long.

A policy that failed for a lock is told of as one that fails once it has gone on for three hours (`LOCK_LASTS`, `TimescalePolicyCoreService`); for any other reason, after three times in a row.

### Compression

TimescaleDB columnar compression provides **80-90% space savings**. `check_results` is segmented by `check_id` (efficient single-check queries) and ordered by `timestamp DESC`:

```sql
ALTER TABLE check_results SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'check_id',
    timescaledb.compress_orderby = 'timestamp DESC'
);

SELECT add_compression_policy('check_results', INTERVAL '7 days', if_not_exists => TRUE);
```

`check_artifacts` (segmented by `check_id`) is also compressed after 7 days. `notification_logs` is not a hypertable and is never compressed.

#### Why 7 Days?

**CRITICAL**: Compressed chunks are **READ-ONLY**. Once compressed, you cannot INSERT, UPDATE, or DELETE. Inserting into a compressed chunk fails with:

```
ERROR: cannot insert into compressed chunk
```

The 7-day delay exists for:

1. **Late-arriving data**: agents store failed reports locally and replay them on reconnect
1. **Agent backlog**: offline agents can be down for hours/days before reconnecting
1. **Data corrections**: rare manual updates to historical data
1. **Write performance**: avoid decompression overhead for recent data

**Trade-off**:

- Recent data (0–7 days): uncompressed, writable, full write performance
- Older data (7+ days): compressed, read-only, 80-90% space savings

**What happens if an agent is offline > 7 days?**

Late-arriving data older than the compression boundary lands in a compressed chunk and is rejected; the error is logged and the agent retries. To recover, decompress the affected chunk:

```sql
-- Find compressed chunks in a date range
SELECT chunk_name, range_start, range_end
FROM timescaledb_information.chunks
WHERE hypertable_name = 'check_results'
  AND is_compressed = true
  AND range_start >= '2026-01-01';

-- Decompress a specific chunk
SELECT decompress_chunk('_timescaledb_internal._hyper_1_5_chunk');
```

After decompression the replayed reports succeed, and the chunk is re-compressed on the next compression job cycle.

**Recommendations**:

- **Monitor agent connectivity**: alert if an agent is offline > 6 days
- **Adjust the compression interval**: if agents routinely go offline for weeks, raise it to 14 or 30 days (`database.compress_after_days` setting)

## Database Service API

Database access is layered (see [`backend.md`](backend.md) for the enforced layering chain). Domain-specific **core services** in `apps/backend/app/services/core/` own transactions and business logic:

- `agent_core_service.py` — agent CRUD and online status
- `check_core_service.py` — check CRUD and upsert
- `check_result_core_service.py` — result ingestion, history, summaries
- `cleanup_core_service.py` — retention and pruning operations

**CRUD modules** (`apps/backend/app/crud/`) are the only layer that issues SQL (`select`, `update`, `delete`, `text`); core services orchestrate transactions on top of them.

## Connection

The connection string is configured via the Pydantic `DatabaseSettings` model (`app/core/config.py`), reached as `settings.database.url` and consumed in `app/db/database.py::get_engine`.

Format: `postgresql+asyncpg://user:password@host:port/database`

Settings are nested under the `DATABASE__` prefix (note the double underscore — `env_nested_delimiter="__"`):

```bash
DATABASE__URL=postgresql+asyncpg://luxswirl:luxswirl@timescaledb:5432/luxswirl
DATABASE__ECHO=false
DATABASE__POOL_SIZE=20
DATABASE__MAX_OVERFLOW=10
```

In an install made with `setup.sh`, that address is the database's superuser, and the server signs in at `DATABASE__APP_URL` instead, which `compose.yml` hands it as its `DATABASE__URL`. `alembic upgrade head`, given both (once per deploy: `setup.sh` in the server's own container, a deploy in the `luxswirl_migrate` service), first makes that role as the superuser, gives it LuxSwirl's tables and TimescaleDB's policies, then migrates as it (`alembic/env.py`), so what a migration makes is the role's own. It makes `pg_stat_statements` too, which the role may not: a migration cannot create an extension of its own. See `DatabaseRoleCoreService` (`services/core/database_role_core_service.py`) and [The server's database role](../deployment/server.md#the-servers-database-role).

With `DATABASE__TLS`, every connection is given one TLS context that verifies the server (`tls_arguments` in `app/db/database.py`, from `app/core/database_tls.py`): the engine, the one-off sessions, the migrations and the driver's own connection that updates TimescaleDB. A new way to connect takes it too. See [A database on another machine](../deployment/server.md#a-database-on-another-machine).

The engine also applies a per-connection `statement_timeout` (5s) and `idle_in_transaction_session_timeout` (30s) so a stray web handler holding a transaction gets killed before it blocks other requests. The maintenance worker lifts these per-transaction with `SET LOCAL ... = 0` for cascading mutations.

## Performance Considerations

### Indexes

All common query patterns on `check_results` are indexed: time-range scans (`timestamp`), per-agent and per-check time-range queries, and the combined `(agent_id, check_id, timestamp)` path.

### Continuous Aggregates

Use the rollup views for dashboards instead of scanning raw `check_results`:

```sql
SELECT
    bucket,
    successful_checks * 100.0 / total_checks AS success_rate_pct,
    avg_latency_ms,
    p95_latency_ms
FROM check_results_5min
WHERE agent_id = '...'      -- UUID
  AND check_id = '...'      -- UUID
  AND bucket >= NOW() - INTERVAL '24 hours'
ORDER BY bucket DESC;
```

Pick `check_results_5min`, `check_results_hourly`, or `check_results_daily` based on the time window being displayed.

### Retention

The 90-day default retention on `check_results` keeps the database manageable while the hourly/daily aggregates preserve long-term trends for 1–5 years. Adjust via the `database.*_retention_days` settings (seeded into the `settings` table at the first start).
