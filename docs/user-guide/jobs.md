# Background Jobs

Jobs are one-time background tasks dispatched to an agent (or run on the server). Unlike checks, which run continuously on an interval, a job executes once and produces a structured JSON result — useful for discovery, diagnostics, and bulk operations. Results auto-purge after 7 days.

**Access:** **Jobs** in the sidebar, or `/jobs`.

| Aspect    | Check                        | Job                                  |
| --------- | ---------------------------- | ------------------------------------ |
| Frequency | Continuous (every N seconds) | One-time                             |
| Purpose   | Health monitoring            | Investigation, discovery, automation |
| Result    | Pass/fail + latency          | Structured JSON                      |
| Lifetime  | Permanent until deleted      | Auto-purges after 7 days             |

______________________________________________________________________

## Job types

| Type               | What it does                                                        | Runs on    | Job timeout | Parameters                                     |
| ------------------ | ------------------------------------------------------------------- | ---------- | ----------- | ---------------------------------------------- |
| `network_discover` | Enumerates the agent's network interfaces and suggests scan targets | Agent only | 30s         | None                                           |
| `network_scan`     | Scans a subnet for responsive hosts and open ports                  | Agent only | 600s        | `subnet`, `ports`, `timeout`, `max_concurrent` |

Both types need network access, so they run on an **agent**, never the server. `network_discover` usually finishes in 5–10s; a `network_scan` of a `/24` takes a few minutes (see [Performance](#performance--tuning)).

### network_scan parameters

| Parameter        | Required | Default                         | Notes                                                                                    |
| ---------------- | -------- | ------------------------------- | ---------------------------------------------------------------------------------------- |
| `subnet`         | Yes      | —                               | CIDR notation (e.g. `192.168.1.0/24`); maximum `/16` (65,536 hosts)                      |
| `ports`          | No       | `22,80,443,3306,5432,8080,8443` | Comma-separated; each `1–65535`. Empty list = ping-only (no port scan)                   |
| `timeout`        | No       | `10`                            | Seconds to wait for each answer (`1–30`): a ping, a name, a port. Raise on slow networks |
| `max_concurrent` | No       | `100`                           | Hosts scanned at once, over the whole subnet (`10–500`)                                  |

`network_discover` takes no parameters — it detects the topology automatically.

### Results

`network_discover` returns the interfaces it found, host context, and the network it suggests scanning:

```json
{
  "interfaces": [
    { "name": "eth0", "ip": "192.168.1.100", "netmask": "255.255.255.0",
      "cidr": "192.168.1.0/24", "gateway": "192.168.1.1", "is_up": true,
      "suggested_scan": "192.168.1.0/24", "suggested_scan_guessed": false,
      "suggested_scan_note": null }
  ],
  "hostname": "prod-agent-01",
  "default_gateway": "192.168.1.1",
  "is_containerized": false,
  "suggested_scan": "192.168.1.0/24",
  "suggested_scan_guessed": false,
  "suggested_scan_note": null,
  "duration_seconds": 2.34
}
```

**Which networks are left out?** Docker's own: on a host, the bridges Docker names (`docker0`, `br-` and 12 hex digits); in a container, an interface joined to such a bridge. They are told by the interface itself, never by its address, so a LAN inside `172.16.0.0/12` is suggested like any other. A Docker network whose bridge was given a name of its own is listed with the rest.

**Is the suggested network known or a guess?** An agent that can read the network's netmask suggests the network as it is (up to a `/16`, the most one scan takes; of a larger one, the `/24` the agent is in). An agent in a container on Docker's own network sees only that network: it can find the LAN's gateway but not the LAN's size, so it assumes a `/24`. `suggested_scan_guessed` is then `true`, `suggested_scan_note` says why, and the job panel marks the network **(a guess)**: check the real netmask before you scan, or run the agent on the host's network (see [An agent in Docker](agents.md#an-agent-in-docker)).

`network_scan` returns the hosts that answered and their open ports:

```json
{
  "subnet": "192.168.1.0/24",
  "hosts_scanned": 254,
  "hosts_responding": 47,
  "hosts_not_tried": 0,
  "hosts_with_ports_not_tried": 0,
  "discovered_hosts": [
    { "ip": "192.168.1.1", "hostname": "router.local", "responds_to_ping": true,
      "open_ports": [80, 443] }
  ],
  "scan_duration_seconds": 245.67
}
```

A scan always ends within its time limit with what it found. It asks every address first, then tries the ports of the hosts that answered in the time left. Where a firewall answers ping and drops connections, many hosts times many ports can take longer than that: a host whose ports were not all tried then names them in `ports_not_tried` (`"8000-8100"`), and the job panel marks it. Such a port may be open. `hosts_not_tried` counts addresses there was no time to ask at all.

The server sorts the hosts by the ports they have open. A host is in **every** category one of its open ports is in, so the counts can add up to more than the hosts found:

| Category | Open ports                                                    | Checks made from it                                            |
| -------- | ------------------------------------------------------------- | -------------------------------------------------------------- |
| Web      | 80, 443, 3000, 5000, 8000, 8080, 8443, 8006, 8007, 8086, 8123 | An HTTP check per port                                         |
| SSH      | 22, 2222                                                      | A TCP check per port                                           |
| Database | 1433, 1521, 3306, 5432, 5433, 6379, 27017                     | A TCP check per port                                           |
| Other    | Every other port (MQTT 1883, DNS 53…)                         | A TCP check per port (host:port); a DNS check for a DNS server |

Some ports say what answers on them, and the panel, the API and MCP name it (`services` on each host):

| Port       | Service               | Check                                                                   |
| ---------- | --------------------- | ----------------------------------------------------------------------- |
| 8006       | Proxmox VE            | HTTP, `https://<host>:8006`                                             |
| 8007       | Proxmox Backup Server | HTTP, `https://<host>:8007`                                             |
| 8086       | InfluxDB              | HTTP, `http://<host>:8086/health`                                       |
| 8123       | Home Assistant        | HTTP, `http://<host>:8123`                                              |
| 1883, 8883 | MQTT, MQTT over TLS   | TCP                                                                     |
| 53         | DNS                   | DNS, asking the host itself for `example.com`: edit it for another name |

The name is a guess from the port alone. Proxmox makes its own certificate unless it was given one, so set **Verify SSL** to No for its checks, or they fail. A scan tries only the ports you give it: add these to **Ports** to have them found. A TCP check made from an earlier scan, before the service was known, still counts as its check. A DNS check is named for the server's address, so two servers that share a name get one each; an earlier TCP check under that name counts for both.

______________________________________________________________________

## Creating a job

1. Click **New Job** to open the creation panel.
1. Pick a **Job Type**.
1. Pick an **Agent** (required — `network_discover`/`network_scan` cannot run on the server).
1. Optionally set **Priority** (see below).
1. Fill in any type-specific parameters, then **Create Job**.

Priority governs queue order — higher runs first; ties are FIFO.

| Priority | Range  | Use for                               |
| -------- | ------ | ------------------------------------- |
| High     | 75–100 | Urgent diagnostics, troubleshooting   |
| Normal   | 25–74  | Standard operations (default: 50)     |
| Low      | 0–24   | Background discovery, non-urgent work |

______________________________________________________________________

## Lifecycle

```
pending → assigned → running → completed
                             ↘ failed
                             ↘ cancelled
```

| Status      | Meaning                               | Actions        |
| ----------- | ------------------------------------- | -------------- |
| `pending`   | Created, waiting for assignment       | Cancel, Delete |
| `assigned`  | Sent to the agent, awaiting execution | Cancel, Delete |
| `running`   | Executing now                         | Cancel, Delete |
| `completed` | Finished; results available           | Delete         |
| `failed`    | Errored; error message available      | Delete         |
| `cancelled` | Cancelled: its result is not kept     | Delete         |

**Auto-purge:** every job gets an `expires_at` 7 days from creation. A background task deletes finished jobs past it, **including their results** (jobs are not archived). Delete a job manually to clean it up sooner.

**Cancelling:** a job the agent has not started never runs: the agent asks the server as it starts each job, and runs it only when the server answers that it is running. A job already running stops at the agent's next heartbeat (every 60 seconds by default): the server names it in its answer, and the agent ends it with every process it started and sends no result. Deleting a running job stops it the same way. The server names it at each heartbeat until the agent has let go of it, so one missed changes nothing. Stopping a running job needs the agent and the server both at a release that does this: with an older one of either, the job runs to its end and only its result is dropped.

**While the server is away:** the agent asks again to start a job, and sends a finished job's result again, for about four minutes past the first attempt (longer when each attempt times out), then gives up. A job it could not start does not run; a result it could not deliver is lost, as it is when the agent stops meanwhile.

**A job the agent never reports on:** an hourly cleanup (`SERVER__JOB_PURGE_INTERVAL_HOURS`) fails a job still `running` 30 minutes past its type's job timeout, and one still `assigned` when its agent has neither started nor finished a job for that long after the longest job timeout. Its error is `No result: the agent did not report one in time`. The job stays `failed`: a result the agent sends after that is not stored, as for any finished job.

**No auto-retry:** a failed job stays failed — create a new one to retry. Failed jobs may still carry partial results.

______________________________________________________________________

## The Jobs page

- **Summary cards:** Total, Running, Completed, Failed, Cancelled.
- **Filters:** Type, Agent (including `server`), Status, Priority, Created (Last Hour → Last 30 Days), and Per Page (10–200, default 50). Filters persist across refresh and navigation.
- **Auto-refresh:** the table polls every 10s (HTMX) — statuses, live running-durations, and the summary cards update without a full reload; your filters, page, and scroll are preserved.

**Table columns:** type icon · Job ID (first 8 of the UUID) · Agent (`server` or agent name) · Status badge · Priority · Created (relative time) · Duration · Actions. The **Cancel** action shows for `pending`/`assigned`/`running`; **Delete** shows for all jobs. Both confirm first.

______________________________________________________________________

## Job detail panel

Click any row to open it. The panel shows:

- **Metadata:** full Job ID, type, agent, priority, created-at, and created-by.
- **Timing:** assigned-at, started-at, completed-at, duration, and expires-at.
- **Parameters** and **Results**, as formatted JSON. Running jobs show a spinner; failed jobs show the error.
- **Actions:** Cancel, Delete, Copy Results, and — for a completed `network_scan` — **Create Checks from Results**, which offers a button per kind of check (ping, web, SSH, database, and TCP or DNS for every other open port) and one per open port of each host. Checks are made only from a completed `network_scan`, at most 10,000 per request (a larger request makes none), and a check whose name the agent already has is skipped, even when two requests run at once. A host's reported hostname is used only if it is a valid DNS name, and its IP only if it is an IP address; a check targets the hostname, else the IP. A host no check can be made for (its address is one the network protection settings block, or its name makes a check name over 255 characters) is refused and named, and the others' checks are made. A check's name is the host's with each dot written as an underscore, so hosts that share a name, or whose names differ only there (`db.1` and `db_1`), get one check: the first host's, the rest counted as skipped.

______________________________________________________________________

## Execution notes

- **Where jobs run.** `network_discover` and `network_scan` run on an agent (which must be online and approved). Server-side jobs exist for bulk/API operations but have no access to agent networks.
- **Queueing.** An agent runs one job at a time; the others wait in `pending`/`assigned`. Order is by priority, then FIFO.
- **Timeouts.** Each type has a job-level timeout (`network_discover` 30s, `network_scan` 600s). Exceeding it marks the job `failed` with a timeout error.

______________________________________________________________________

## Common workflows

**Discover targets, then monitor them.** Run `network_discover` on the agent → copy a `suggested_scan` CIDR from the result → run `network_scan` on that CIDR with the ports you care about → on the completed scan, click **Create Checks from Results** and select hosts.

**Make every check of a site at once.** Over the admin API, or with an AI assistant, `create_checks_from_job` takes a template: which host and port gets which check, tags and settings, each under its host's ping check ([Checks from a scan, by template](admin-api.md#checks-from-a-scan-by-template)).

**See what is not watched yet.** `GET /api/v1/admin/jobs/{id}/coverage`, or `get_scan_coverage` for an AI assistant, lists the hosts and open ports of a completed scan that no check of its agent watches ([what it compares](admin-api.md#what-a-scan-found-that-no-check-watches)). `suggest_check_parents` then says which checks belong under their machine's ping check.

**Check connectivity.** Run `network_scan` with `ports` empty (ping-only), a low `timeout`, and high `max_concurrent`, then compare `hosts_responding` against what you expect — missing hosts are unreachable from the agent.

**Audit open ports.** Run `network_scan` with just the port of interest (e.g. `3389`) and review which hosts list it in `open_ports`.

______________________________________________________________________

## Performance & tuning

`network_scan` speed depends on subnet size, port count, `max_concurrent`, network latency, and `timeout`.

- **Fast scan:** high `max_concurrent` (200–500), low `timeout` (5s), few ports.
- **Thorough scan:** lower `max_concurrent` (50–100), higher `timeout` (15s), more ports.
- **Large networks:** each silent address is waited on for the whole `timeout`, so a scan can take *addresses × `timeout` ÷ `max_concurrent`* seconds. One that could pass the 10-minute limit is refused when you create it. A `/20` fits the defaults; a `/16` needs `max_concurrent` 500 and a `timeout` of 4 or less. **Scan This Network** on a discovery's result fills in values that fit.

A scan runs one ping per host being scanned and opens at most 256 connections at once. If the agent's machine runs out of something to look with (open files, processes, memory), the job **fails** and says so: a completed scan has looked at every address and port but those its result names as not tried.

______________________________________________________________________

## Troubleshooting

| Symptom                                                         | Likely cause                                                             | Fix                                                                                                                                                |
| --------------------------------------------------------------- | ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Stuck in `pending`                                              | Agent offline or not pulling jobs                                        | Confirm the agent is online; check its logs; reload it; wait ~60s for the next pull                                                                |
| Stuck in `assigned`                                             | Agent received it but is busy, or could not reach the server to start it | Check agent resource use and its log; wait, or cancel and create it again. One the agent lost is failed later by the cleanup                       |
| Stuck in `running`                                              | Long-running scan                                                        | A scan ends within 10 min; check agent logs; cancel it (it stops at the agent's next heartbeat), or the hourly cleanup fails it once it is overdue |
| `failed` with timeout                                           | Exceeded the job timeout                                                 | Smaller subnet, higher `max_concurrent`, or split into multiple jobs                                                                               |
| Scan finds no hosts                                             | Wrong subnet, firewall, or network unreachable from the agent            | Verify the CIDR; `docker exec luxswirl_agent ping <host>`; run `network_discover` first; allow ICMP from the agent                                 |
| Incomplete results                                              | `timeout` too low or hosts slow                                          | Raise `timeout` (15–20s); lower `max_concurrent`                                                                                                   |
| `failed`, "could not run ping" or "could not open a connection" | The agent's machine is short of open files, processes or memory          | Lower `max_concurrent`, or raise the agent container's limits                                                                                      |
| Can't delete a job                                              | Insufficient permission, or already purged                               | Confirm your account can modify jobs; refresh (it may have auto-purged)                                                                            |

______________________________________________________________________

## Not yet supported

Scheduled/recurring jobs — jobs are one-time today, started from the **Jobs** page.

______________________________________________________________________

## Related

- [Agents](agents.md) — the agents that execute jobs
- [Checks](checks.md) — turning scan results into checks
- [Dashboard](dashboard.md) — monitoring newly discovered targets
