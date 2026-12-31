# Database Health

The Database Health page provides monitoring and metrics for TimescaleDB performance, storage, compression, and retention policies.

**Access:** **Database Health** in the sidebar, or `/database-health`. Requires an **admin** account.

When TimescaleDB's own jobs keep failing, the page begins with [**Policies That Fail**](#policies-that-fail). It has six more parts: a **Storage Breakdown** grid (a card per hypertable/table with size, chunk count, and compression status — `check_results`, `check_results_hourly`/`_daily`, `agent_metrics`, `check_artifacts`, and a Total Database summary), an **Active Retention Policies** section, a **Data Growth Over Time** chart, what [maintenance](#the-two-charts) finds wasted and gives back, the [**Slowest Statements**](#slowest-statements), and a **Refresh** button (top-right) to re-pull all metrics after maintenance.

______________________________________________________________________

## Storage concepts

### Hypertables vs regular tables

|                         | Hypertable (TimescaleDB)         | Regular table (PostgreSQL)                  |
| ----------------------- | -------------------------------- | ------------------------------------------- |
| Data                    | Time-series, partitioned by time | Standard relational                         |
| Partitioning            | Automatic, into time **chunks**  | None                                        |
| Compression / retention | Supported (per-chunk)            | Manual                                      |
| Optimized for           | Time-range queries               | General queries                             |
| Examples                | `check_results`, `agent_metrics` | `checks`, `agents`, `latest_pass_artifacts` |

### Chunks

TimescaleDB partitions each hypertable into chunks, each covering a time interval (default 1 day for `check_results`). Chunks can be compressed individually, and retention drops entire chunks. A higher chunk count means more granular time coverage — e.g. 90 chunks with 1-day chunks ≈ 90 days of data. Chunks matter because time-range queries only scan the relevant chunks, compression operates per chunk, and retention drops whole chunks at once.

### Compression

TimescaleDB compresses old chunks using columnar compression (typically **80–90%** reduction). Compressed chunks are read-only but still queryable, and compression runs automatically via a policy. The **compression ratio** shown on the Total Database card is the share of chunks compressed:

```
ratio = (compressed_chunks / total_chunks) × 100
Total: 100   Compressed: 85   Uncompressed: 15   →   85%
```

Typical savings: check results 80–90%, agent metrics 85–95% (e.g. 1 GB uncompressed → ~100 MB compressed). The status shows **Compressed** (green) or **Uncompressed** (gray) per hypertable.

### Connections in use

The Total Database card also says how many database connections the server holds as the page is drawn, of the most it may. This page holds one itself. To see it over time, or be told, use [the metrics](settings.md#when-the-database-connections-run-out).

### Retention

A retention policy automatically deletes data older than a set duration, operating at the chunk level (drops entire chunks), on a schedule (typically daily). It prevents unbounded growth. Duration is configured in Settings → Defaults → Database Settings; the default for `check_results` is 90 days (range 7–3650 days, i.e. up to 10 years).

```
Hypertable: check_results   Retain: 90 days
Effect: data older than 90 days is automatically deleted
```

> ⚠️ Retention is permanent — deleted data cannot be recovered. Keep backups if you need the history.

______________________________________________________________________

## Policies that fail

TimescaleDB deletes old rows, compresses and brings the hourly and daily figures up to date by itself, in jobs called policies. While each works, the page says nothing of them. One that meets a backup gives up on the table within seconds, so that nobody waits behind it, and tries again until the backup is over; that is no trouble until it has gone on for three hours. Once one of LuxSwirl's has failed three times in a row for any other reason, with no success since, it is listed with its table, how often and since when it has failed, and its last error. The lines above the table say what may be left undone meanwhile, and what to run. A policy can fail after it did its work: the number of chunks and the table sizes on this page show whether old data goes.

The usual cause is a TimescaleDB in the database that is older than its server's. The database of `compose.yml` updates it as it starts, and its log says when it could not; `./setup.sh` tries again, after a backup. A database of your own is yours to update: [TimescaleDB's version](../deployment/server.md#timescaledbs-version). For any other error the database's log says more: `docker compose logs timescaledb`.

It is told of as well: on the [Alerting page](alerting.md), and by an alert about LuxSwirl itself that has **A scheduler job that fails** ticked. Policies that fail together are one problem. A policy you switched off is none.

______________________________________________________________________

## Storage breakdown details

### `check_results` (hypertable)

The primary time-series data — every check execution result.

- **Structure:** partitioned by the `timestamp` column; chunk interval 1 day (default); composite primary key `(id, timestamp)`.
- **Typical size:** ~1.2 KB per result. Example: 100 checks × 60s interval × 1,440 min/day = 144,000 results/day ≈ 170 MB/day.
- **Compression:** compresses chunks older than 7 days (default); 80–90% reduction; compressed chunks remain queryable.
- **Retention:** default 90 days (configurable).
- **Growth factors:** number of checks, check interval (60s makes more than 300s), and result size (JSON checks with large responses).

### `agent_metrics` (hypertable)

Agent performance metrics (CPU, memory, queue depth).

- **Structure:** partitioned by `timestamp`; reports sent every 60 seconds per agent.
- **Typical size:** ~5–10 KB per report. 1 agent × 60s = 1,440 reports/day ≈ 7–15 MB/day; 10 agents ≈ 70–150 MB/day.
- **Compression:** 85–95% typical.
- **Retention:** default 30 days (shorter than `check_results` — less critical long-term).

### `check_artifacts` (hypertable) and `latest_pass_artifacts` (regular table)

The screenshots and Playwright traces of synthetic checks: of every failed run in `check_artifacts`, and of each check's newest passing run in `latest_pass_artifacts`, where a newer run's take their place ([which runs keep them](../guides/synthetic-checks-guide.md#which-runs-keep-their-artifacts)).

- **Structure:** binary data in a `data` `bytea` column, one row an artifact.
- **Typical size:** 0.5–5 MB a run, most of it the trace. `latest_pass_artifacts` holds one run a check and does not grow with time; `check_artifacts` grows with the runs that fail.
- **Retention:** default 30 days, for both, set in Settings → Defaults → Database Settings.
- **Growth factors:** synthetic checks that fail often, and how large their pages are.

### `check_results_hourly` and `check_results_daily` (continuous aggregates)

Pre-computed rollups for faster dashboard queries.

- **Hourly:** aggregates results by hour; used for 24-hour and 7-day dashboard views.
- **Daily:** aggregates by day; used for 30-day, 90-day, and 1-year views.
- **Benefits:** faster dashboard loads, simpler queries, lower load on raw data for historical views.
- **Storage:** much smaller than raw data — e.g. 1 GB raw → ~10 MB hourly → ~1 MB daily.
- **Refresh:** maintained automatically by TimescaleDB refresh policies.

______________________________________________________________________

## Data growth chart

Visualizes how storage increases over time. **Time ranges:** Last 24 Hours (hourly buckets), Last 7 Days (daily, default), Last 30 Days, Last 90 Days, Last Year (weekly buckets). **Series:** Results (blue), Artifacts (purple), Checks (green, minimal), Agent Metrics (orange), and a combined Total line. Y-axis is storage in MB; hover for exact values.

### Interpreting the chart

| Pattern                  | Meaning                                                                                         |
| ------------------------ | ----------------------------------------------------------------------------------------------- |
| **Steady linear growth** | Normal — consistent check execution, predictable storage needs                                  |
| **Sudden spikes**        | New checks added, increased frequency, large artifacts stored, or retention not running         |
| **Flattening (plateau)** | Retention is working — old data dropped as fast as new data is added (the desired steady state) |
| **Decreasing**           | Compression activating and reclaiming storage                                                   |

```
Steady:   Day 1: 100 MB → Day 2: 125 MB → Day 3: 150 MB   (~25 MB/day)
Plateau:  Day 1–30: 0 → 3 GB, then Day 31–60 flat at ~3 GB  (retention kicking in at 30 days)
```

### Capacity planning

```
Daily rate (7-day view):
  7 days ago: 2,500 MB    Today: 2,675 MB
  (2,675 − 2,500) / 7 = 25 MB/day

Project:
  Current: 2,675 MB    Daily growth: 25 MB
  Days until 10 GB: (10,000 − 2,675) / 25 = 293 days
```

If growth is too fast, reduce the retention period (Settings → Defaults → Database Settings → Check Results Retention Days) or lengthen check intervals.

______________________________________________________________________

## Slowest statements

The 20 statements that cost the database most, from PostgreSQL's own [pg_stat_statements](https://www.postgresql.org/docs/18/pgstatstatements.html). Look here when pages are slow.

| Column         | What it says                                                                                         |
| -------------- | ---------------------------------------------------------------------------------------------------- |
| **Statement**  | The query, or the name of another command. A long query opens on a click                             |
| **Calls**      | How often it ran                                                                                     |
| **Total time** | All its runs together. **Most time in total** sorts by it: what keeps the database busy              |
| **Mean time**  | One run on average. **Slowest on average** sorts by it: what a person waits for, or a rare heavy job |
| **Rows**       | The rows all its runs returned or changed                                                            |

- The line under the title says since when the figures count. They last through a restart of the database, but not through a crash of it or a restore.
- **Start afresh** (click twice) drops them and counts from now: do it before a change, to see what the change did. Another database on the same PostgreSQL server keeps its own.
- What is shown of a statement:
  - A query (`SELECT`, `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `VALUES`, `TABLE`, `WITH`) is shown with its keywords and the names in it: tables, columns, and any alias somebody gave. `$1` stands for a value PostgreSQL took out itself, and `***` for a string or number it left in. Comments are left out.
  - Any other command is shown by its name alone, such as `ALTER ROLE`, `SET`, `VACUUM` or `CALL`, since PostgreSQL keeps most of those as they were typed, a password among them. So several lines can read the same: each is a different command, on another table for one. Which tables a maintenance run vacuumed is in its history on the **Scheduler** page.
  - A statement of another database on the server is not listed.
  - LuxSwirl reads what its own database role ran: the server's statements, and TimescaleDB's policies. What another role ran, such as you at `psql` as `luxswirl`, is one line without its text, `(another role's statement)`: PostgreSQL keeps some as they were typed, a new password among them.

**"The database does not count its statements yet"** means PostgreSQL was started without `pg_stat_statements`, or the extension is not in LuxSwirl's database. The page names the steps. Nothing else depends on it. An install made with `setup.sh` has it.

PostgreSQL loads what `compose.yml` names, whatever `ALTER SYSTEM SET shared_preload_libraries` says. To load a library of your own as well, name all of them in a `compose.override.yml` beside it, then run `./setup.sh`:

```yaml
services:
  timescaledb:
    command: ["postgres", "-c", "shared_preload_libraries=timescaledb,pg_stat_statements,auto_explain"]
```

______________________________________________________________________

## Compression statistics

The page shows total chunks, compressed chunks, uncompressed chunks, and the compression ratio. Recent chunks remain uncompressed for fast writes; older ones get compressed.

```
Total chunks: 100   Compressed: 85   Uncompressed: 15   Ratio: 85%
```

**How compression runs:** a policy compresses chunks older than a threshold (default 7 days), automatically on schedule:

1. A chunk ages past the threshold (e.g. 7 days old).
1. The compression policy job triggers.
1. The chunk is compressed atomically using columnar format.
1. The original uncompressed data is deleted.
1. The compressed chunk remains queryable (read-only).

**Performance:** compressed chunks are read-only (slower writes) but read similarly or faster (columnar). Recent uncompressed data is unaffected.

**Configuration** (Settings → Defaults → Database Settings → "Compression After Days", default 7):

```
Compress After Days: 3   → less storage, chunks become read-only sooner
Compress After Days: 14  → more storage, chunks stay writable longer
```

**Best practice:** compress after your typical data-update window. If you never update old data, compress aggressively (3–7 days).

______________________________________________________________________

## Retention policies

The **Active Retention Policies** section shows each hypertable and its retention (e.g. `check_results` → 90 days, `agent_metrics` → 30 days). It is what TimescaleDB applies; if `check_results` shows other days than the **Check Results Retention** setting, save the setting to make the policy follow it.

**How retention runs** (on schedule, typically daily ~3 AM):

1. The policy job runs.
1. It identifies chunks older than the retention period.
1. It drops entire chunks atomically.
1. Storage is reclaimed immediately.

```
Retention: 90 days   Today: 2025-11-11
→ chunks older than 2025-08-13 are dropped
```

**Configuring** (Settings → Defaults → Database Settings):

- **Check Results Retention Days** — default 90, range 7–3650.
- **Notification Logs Retention Days** — default 90, range 0–3650; 0 keeps every log.
- **Artifacts Retention Days** — default 30, range 1–365.

Notification logs and artifacts are deleted by the scheduler jobs **Cleanup Old Notification Logs** (daily, 2:30) and **Cleanup Old Check Artifacts** (daily, 3:30), which read these settings.

A change of Check Results Retention first runs about six hours later and then daily, and drops anything older than the new duration. (Reducing 90 → 30 means that run drops all results older than 30 days; the hourly and daily aggregates keep their history for their own retention.) A change of Artifacts Retention runs at once. You may save either during a backup: the answer comes at once, and what is too old is deleted after the backup.

> ⚠️ Data deleted by retention cannot be recovered — ensure backups if you need the history.

### Retention vs compression

They serve different purposes — **compression** reduces storage while keeping data; **retention** deletes old data permanently. The typical lifecycle:

```
Day 0–7:   uncompressed, writable        Day 1:  1 GB uncompressed
Day 7–90:  compressed, read-only         Day 8:  100 MB compressed (90% saved)
Day 90+:   deleted by retention          Day 90: 100 MB → Day 91: 0 MB (deleted)
```

______________________________________________________________________

## Maintenance jobs

Two jobs on the **Scheduler** page (admin) keep the tables in shape. Each has its history, an on/off switch and **Run**.

| Job                            | Default | When                                                                     | What it does                                                                                                                                                                 |
| ------------------------------ | ------- | ------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Database Maintenance**       | on      | Every 24 hours unless changed (below), first an hour after it is created | Plain `VACUUM ANALYZE` of each table past 10% or 1,000 dead rows, then the aggregates' refresh. Reads and writes go on meanwhile                                             |
| **Full Vacuum (locks tables)** | off     | Every half hour, but only within its hours (default 02:00 to 04:00)      | `VACUUM FULL` of a table with over 10,000 dead rows that are more than half of it, one table a run, in no fixed order. The table is locked, reads included, until it is done |

A run's history lists what it vacuumed, the space given back, and each step that failed.

**How often maintenance runs** is **Database Maintenance Interval (hours)** (Settings → Defaults → Database Settings), 1 to 168. It takes effect at once: the job runs next within the new interval. While it is 0, the default, the server's own variable `SERVER__DATABASE_MAINTENANCE_INTERVAL_HOURS` (24) decides, read at each start. Once set, the setting wins, and a restart never changes it back; reset it to hand the choice back to the variable.

### The two charts

The page draws the last 90 days, as long as the jobs' history is kept, one point or bar a day:

- **Wasted Space Over Time**: for each table that had any, the space its dead rows took as the day's maintenance found it, before it vacuumed. It is an estimate, the table's size times its share of dead rows; with several runs in a day, the most is drawn. A day no run looked is left out, and the line goes on past it. Space that keeps growing from day to day means maintenance runs too seldom, or something holds the dead rows, such as a transaction left open.
- **Space Given Back**: what the day's runs returned to the disk, **Database Maintenance** and **Full Vacuum** apart. Plain vacuuming lets a table use its space again and returns little of it, so a low figure there is no fault.

The charts' figures are in the table under them.

**Plain VACUUM is enough for nearly every install.** It lets a table use its dead rows' space again. `VACUUM FULL` also gives that space back to the disk, so it pays after a very large delete, when the disk needs the room. Turn the job on for that, and off again after.

Its hours are **Full Vacuum Start Hour** and **Full Vacuum Window (hours)** (Settings → Defaults → Database Settings), in the Default Timezone. A run by hand keeps to them too, and to the switch: it is held back, and says why. It starts on no table once the hours are over, but goes on with the one it is on, so leave room for the largest. It gives up on a table that is in use for more than 5 seconds, and tries again half an hour later. A rewrite not done in two hours is given up, and the job turns itself off: another try would lock the table as long for nothing.

A run by hand that takes longer than your proxy waits (60 seconds in the nginx files here) ends in a timeout on the page. The run itself goes on, and its history says how it ended.

______________________________________________________________________

## Table row counts and sizes

Not shown in the UI but available through direct database queries, for key tables (`check_results`, `checks`, `agents`, `check_artifacts`, `latest_pass_artifacts`): row count, oldest record, newest record, raw size (bytes), and a human-readable size.

```
check_results:
  Row count: 97,092
  Oldest: 2025-11-07 10:00:00   Newest: 2025-11-11 15:32:01
  Size: 459 MB
```

______________________________________________________________________

## Troubleshooting

### Database growing too fast

Storage is increasing rapidly. Likely causes: too many checks (100+ at 60s), short intervals (10–30s generate massive data), large synthetic artifacts, retention not running, or compression disabled.

1. **Review check count and intervals** — Checks page, sort by interval; raise intervals for non-critical checks (60s → 300s ≈ 80% less data).
1. **Enable and verify compression** — the breakdown should show "Compressed" for older hypertables; if "Uncompressed", enabling the policy requires a database migration.
1. **Reduce retention** — Settings → Database Settings; lower Check Results Retention Days from 90 to 30/60 (less history, less storage).
1. **Tame synthetic artifacts** — only failed runs add up: fix or disable a synthetic check that keeps failing, or lower Artifacts Retention.
1. **Monitor the rate** — Data Growth Chart (7 days), compute MB/day, project ahead.

### Compression not working

Storage isn't decreasing, ratio is low, chunks show "Uncompressed".

```sql
-- Is the compression policy present?
SELECT * FROM timescaledb_information.jobs WHERE proc_name = 'policy_compression';

-- Which chunks are compressed? (older-than-threshold chunks should be)
SELECT chunk_name, range_start, range_end, is_compressed
FROM timescaledb_information.chunks
WHERE hypertable_name = 'check_results'
ORDER BY range_end DESC;

-- Manually run the job (get <job_id> from the jobs query above)
CALL run_job(<job_id>);
```

If no policy exists, enabling compression requires a database migration.

### Retention policy not running

The database keeps growing and old data isn't deleted.

```sql
-- Is the retention policy present?
SELECT * FROM timescaledb_information.jobs WHERE proc_name = 'policy_retention';

-- Manually run it
CALL run_job(<job_id>);

-- Add one if missing
SELECT add_retention_policy('check_results', INTERVAL '90 days');
```

Also confirm the Active Retention Policies section shows a configured duration; if it's missing, the policy isn't configured.

### High artifact storage

`check_artifacts` is very large (>1 GB). Only failed runs of synthetic checks add to it, so one that has failed for days at a short interval is the usual cause. After an upgrade from 2026.12.6 or earlier it also holds what passing runs stored before, until the retention deletes it.

1. **Find what fails** — Status page, filter Type = Synthetic and Status = Down; fix, disable or slow down a check that keeps failing.
1. **Lower the retention** — Settings → Defaults → Database Settings, **Artifacts Retention**. The next daily cleanup deletes what is older, and TimescaleDB gives a whole day's space back at once.

### Chart not loading

Spinner forever or an error. Causes: no data (fresh install), the range too large for the data present, a query timeout, or a JS error.

1. Check the browser console (F12 → Console) for JS errors or failed requests.
1. Try a shorter range (24 Hours / 7 Days).
1. Verify data exists — the breakdown should show non-zero `check_results` size.
1. Check the network tab for the `/database-health/chart-data` request and its response.

______________________________________________________________________

## Best practices

**Storage management:**

- Review the Database Health page weekly; track the growth rate via the chart; catch anomalies early.
- Enable compression on all hypertables, with a 7-day threshold (balance writable period vs storage); keep the ratio above 80%.
- Set retention by business need and capacity — start at 90 days, shorter for `agent_metrics` (30) than `check_results` (90).
- Calculate the daily growth rate monthly and project storage 6–12 months ahead; upgrade storage before hitting capacity.

**Performance:**

- Lean on continuous aggregates (hourly/daily) for dashboards — they cut query load on raw data and are maintained automatically.
- Keep proper indexes on hypertables and regularly VACUUM/ANALYZE.
- Size the connection pool sensibly (Settings; default 20) — balance concurrency and resource use.

**Backup and recovery:**

- Automate daily backups, test restore procedures, and store backups off-site.
- Data dropped by retention can't be recovered from backups older than the retention window — back up before reducing retention.
- Document your compression and retention policies in your disaster-recovery plan and test a full restore.

______________________________________________________________________

## Related

- [Settings](settings.md) — configuring retention and compression
- [Dashboard](dashboard.md) — how aggregates speed up historical views
- [Agents](agents.md) — agent-metrics storage
