# MCP server

LuxSwirl serves the [Model Context Protocol](https://modelcontextprotocol.io) at `/mcp`, so an AI agent (Claude, an IDE assistant, a script built on an MCP client) can run LuxSwirl as a person does in the web UI: see what is down and why, create and tag checks, set up alerts and who they notify, build status pages, and manage agents, users and settings. What a given agent may do is its token's to decide.

## Connecting

The server speaks Streamable HTTP at `https://<your LuxSwirl>/mcp` (with or without the trailing slash), POST only: it is stateless and answers in JSON, so it opens no event stream. An agent authenticates with a personal API token, the same `lsw_` token the [admin API](admin-api.md) takes, created in **My Account** → **API Tokens** (a registration key, `luxswirl_rk_`, is for monitoring agents and gets `401` here):

```json
{
  "mcpServers": {
    "luxswirl": {
      "type": "http",
      "url": "https://luxswirl.example.com/mcp/",
      "headers": { "Authorization": "Bearer lsw_..." }
    }
  }
}
```

The token can also be sent as `X-API-Key: lsw_...`, for clients that take no `Authorization` header.

The agent acts as the token's user, narrowed by the token's [scopes](admin-api.md#scopes): it lists and may call only the tools both allow. Give an agent a token made for it, with the least access it needs; **Read only** is enough to diagnose.

In Claude Code:

```bash
claude mcp add --transport http luxswirl https://luxswirl.example.com/mcp --header "Authorization: Bearer lsw_..."
```

## Tools

A client reads the tools and what each takes when it connects, and may keep them: after an upgrade, start the client again, and a new tool or argument shows up. An argument this page names that the client does not offer is one it has not read yet.

Call `whoami` first: it names the token's user, role and scopes, and the tools it may call.

**Questions** (each answers in one call what would take many)

| Tool                                                    | Scope                                                 | Role | Answers                                                                                                                                                                                                                                                                                                                      |
| ------------------------------------------------------- | ----------------------------------------------------- | ---- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fleet_health`                                          | `checks:read` and `agents:read`                       | any  | What needs a look now: the checks down, flapping (3 or more outages in 6 hours), slower than usual (twice the past week's mean, over the last hour) or silent, the heartbeats that are late, and the agents offline, unapproved, on another version, off the clock or losing reports, and what is wrong with LuxSwirl itself |
| `what_happened`                                         | `checks:read` and `notifications:read`                | any  | Each outage of the last hours (up to a week): when, how long, whether it is over, its error, what was sent about it, and what a maintenance window held                                                                                                                                                                      |
| `recurring_outages`                                     | `checks:read`                                         | any  | The checks that [fail on a schedule](outages.md#outages-that-repeat-on-a-schedule): the period, the times of day and how long they usually last                                                                                                                                                                              |
| `search_failed_results`                                 | `checks:read`                                         | any  | Failed results across every check [by what they say](outages.md#what-failed-with-this-error): text in the error, its kind or category, or an HTTP status, counted by check with the first and the last                                                                                                                       |
| `uptime_report`                                         | `checks:read`, and `status_pages:read` by status page | any  | [Uptime, outages, downtime and the worst checks](outages.md#an-uptime-report) over 7, 30 or 90 days for each tag, status page or check                                                                                                                                                                                       |
| `acknowledge_outage`, `withdraw_outage_acknowledgement` | `checks:read` and `alerts:write`                      | any  | Say that you are [on an outage](outages.md#im-on-it) that goes on, or that nobody is, by its `started_at`; nothing is held back                                                                                                                                                                                              |
| `explain_alerts`                                        | `checks:read`, `alerts:read` and `notifications:read` | any  | Whether an outage of one check would be told, and to whom; what holds each alert back (off, snoozed, a maintenance window, the check it depends on down, no provider, a rate limit); how its last notification went                                                                                                          |
| `suggest_check_parents`                                 | `checks:read` and `jobs:read`                         | any  | Which checks to have depend on their machine's ping check, and which dependents' parent pings another machine                                                                                                                                                                                                                |

**Checks**

| Tool                                                                              | Scope                         | Role        | Does                                                                                                                                                                                                                              |
| --------------------------------------------------------------------------------- | ----------------------------- | ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `list_checks`, `get_check`, `count_checks`                                        | `checks:read`                 | any         | Checks with their health, filtered by agent, type, tag, enabled, health or search; how many match, and their tags                                                                                                                 |
| `get_check_results`, `get_check_result`, `get_check_history`, `get_check_summary` | `checks:read`                 | any         | A check's raw results (`success: false` for the failed ones alone), one of them whole, or bucketed or counted over the last hours or since a time; `max_points` keeps a history short                                             |
| `get_check_artifact`                                                              | `checks:read`                 | editor      | What a synthetic check's browser recorded in one run. A screenshot comes back as an image the assistant looks at, up to 3.75 MB and 8,000 pixels a side; a larger one, and a trace, as the address a signed-in editor opens it at |
| `create_check`, `update_check`, `clone_check`, `enable_check`, `disable_check`    | `checks:write`                | editor      | Make, change or copy one check; copying one with alerts needs `alerts:write` too                                                                                                                                                  |
| `test_check`                                                                      | `checks:write`                | editor      | Run a check once on an agent before you save it, and get its result: nothing is stored and nobody is told. A synthetic one needs an admin's token with `checks:admin`                                                             |
| `run_check_now`, `get_check_run`                                                  | `checks:write`, `checks:read` | editor      | Run a saved check now, enabled or not, and get its result; read a run that was still open                                                                                                                                         |
| `delete_check` ⚠                                                                  | `checks:write`                | editor      | Delete a check and its history                                                                                                                                                                                                    |
| `list_check_dependents`, `set_check_dependents`                                   | `checks:read`, `checks:write` | any, editor | The checks that stay quiet while this one is down                                                                                                                                                                                 |
| `bulk_create_checks`                                                              | `checks:write`                | editor      | Many checks from a list of URLs; attaching alerts needs `alerts:write` too                                                                                                                                                        |
| `bulk_enable_checks`, `bulk_disable_checks`, `bulk_update_checks`                 | `checks:write`                | editor      | Change up to 10,000 checks in one call, `add_tags` and `remove_tags` among them; assigning an alert needs `alerts:write` too                                                                                                      |
| `bulk_delete_checks` ⚠                                                            | `checks:write`                | editor      | Delete many checks                                                                                                                                                                                                                |
| `export_checks`, `import_checks` ⚠                                                | `checks:read`, `checks:admin` | admin       | Copy an agent's checks to another agent or server, whole                                                                                                                                                                          |

**Shared scripts** (one synthetic script that several checks run; see [Synthetic checks](../guides/synthetic-checks-guide.md#sharing-one-script))

| Tool                               | Scope          | Role   | What it does                                         |
| ---------------------------------- | -------------- | ------ | ---------------------------------------------------- |
| `list_scripts`, `get_script`       | `checks:read`  | editor | Each script, and how many checks and agents run it   |
| `create_script`, `update_script` ⚠ | `checks:admin` | admin  | Keep one, or change it for every check that names it |
| `delete_script` ⚠                  | `checks:admin` | admin  | Delete one no check runs                             |

`update_check` and `bulk_update_checks` take `script_ref` and `script_params`, so one call moves every check a filter finds onto a script.

**Secrets** (credentials checks refer to by name; see [Secrets](secrets.md))

| Tool                               | Scope           | Role   | What it does                                                                                   |
| ---------------------------------- | --------------- | ------ | ---------------------------------------------------------------------------------------------- |
| `list_secrets`, `get_secret`       | `secrets:read`  | editor | Each secret's addresses, agents and use, never its value                                       |
| `create_secret`, `update_secret` ⚠ | `secrets:admin` | admin  | Make one, or change it. A value sent here stays in the conversation: set it on the web instead |
| `delete_secret` ⚠                  | `secrets:admin` | admin  | Delete one no check refers to                                                                  |

**Heartbeats** (checks whose job calls the server; see [Heartbeats](heartbeats.md))

| Tool                                                                | Scope          | Role   | Does                                                                                                                                                                  |
| ------------------------------------------------------------------- | -------------- | ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `list_heartbeats`, `get_heartbeat`                                  | `checks:read`  | any    | Each heartbeat, its health, its last call and when the next is missed; the address its job calls for an editor alone. `list_checks` leaves them out                   |
| `list_heartbeat_calls`, `get_heartbeat_call`, `list_heartbeat_runs` | `checks:read`  | any    | Each call its job made and what one of them sent (the text for an editor alone), and its runs: when each began, how long it took and how it ended                     |
| `create_heartbeat`, `update_heartbeat`                              | `checks:write` | editor | Make one, with the address its job is to call, or change it                                                                                                           |
| `replace_heartbeat_address` ⚠                                       | `checks:write` | editor | A new address, for one that leaked; the old one is refused at once                                                                                                    |
| `delete_heartbeat` ⚠                                                | `checks:write` | editor | Delete one and its history                                                                                                                                            |
| `preview_heartbeat_schedule`                                        | `checks:read`  | any    | The next five times of a cron line or a timer's `OnCalendar` lines before they are saved, or why they cannot be read                                                  |
| `export_heartbeat`                                                  | `checks:read`  | any    | A heartbeat's settings as `create_heartbeat` takes them, without its address                                                                                          |
| `list_heartbeat_groups`, `get_heartbeat_group`                      | `checks:read`  | any    | [Groups](heartbeats.md#the-same-job-on-many-hosts): one key for the jobs of many hosts, with their defaults and the heartbeats each made; the key for an editor alone |
| `create_heartbeat_group`, `update_heartbeat_group`                  | `checks:write` | editor | Make one, with its key, or change it                                                                                                                                  |
| `replace_heartbeat_group_key` ⚠, `revoke_heartbeat_group_key` ⚠     | `checks:write` | editor | A new key, or none: every job that calls with the old one is refused at once                                                                                          |
| `delete_heartbeat_group` ⚠                                          | `checks:write` | editor | Delete one and its key; its heartbeats stay, each at an address of its own                                                                                            |

**Alerts and notifications**

| Tool                                                                                                                          | Scope                                                                | Role   | Does                                                                                                                                             |
| ----------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `list_alerts`, `get_alert`                                                                                                    | `alerts:read`                                                        | any    | Alert rules, with their providers and checks                                                                                                     |
| `create_alert`, `update_alert`, `enable_alert`, `disable_alert`, `set_alert_providers`, `set_alert_checks`                    | `alerts:write`                                                       | editor | Set up a rule, who it notifies and what it covers                                                                                                |
| `delete_alert` ⚠                                                                                                              | `alerts:write`                                                       | editor | Delete a rule                                                                                                                                    |
| `snooze_alert_check`, `unsnooze_alert_check`                                                                                  | `alerts:write`                                                       | any    | Hold back, or resume, a rule for one check                                                                                                       |
| `alerting_health`                                                                                                             | `alerts:read`, `checks:read`, `agents:read` and `notifications:read` | any    | [Would anybody be told](alerting.md)? What stands in the way, in words, and which agents [watch LuxSwirl](emergency-alerts.md)                   |
| `add_starter_alerts`                                                                                                          | `alerts:write`                                                       | editor | Make the alerts an install should have and has none of                                                                                           |
| `accept_alerting_finding`                                                                                                     | `alerts:write` and `checks:read`                                     | editor | [Leave a finding so on purpose](alerting.md#leaving-something-out-on-purpose): no alert of a kind, or checks that have none                      |
| `take_back_alerting_finding`                                                                                                  | `alerts:write`                                                       | editor | Show an accepted finding as something to see to again                                                                                            |
| `list_platform_alerts`, `get_platform_alert`                                                                                  | `alerts:read`                                                        | any    | The alerts about LuxSwirl itself                                                                                                                 |
| `create_platform_alert`, `update_platform_alert`, `snooze_platform_problem`, `unsnooze_platform_problem`                      | `alerts:write`                                                       | editor | Be told of what is wrong with LuxSwirl itself, or not for a while                                                                                |
| `delete_platform_alert` ⚠                                                                                                     | `alerts:write`                                                       | editor | Delete one                                                                                                                                       |
| `set_outside_watch`, `call_outside_watch`                                                                                     | `alerts:admin`                                                       | admin  | The address outside that is told the server is alive                                                                                             |
| `delete_outside_watch` ⚠                                                                                                      | `alerts:admin`                                                       | admin  | Forget it                                                                                                                                        |
| `list_maintenance_windows`, `get_maintenance_window`                                                                          | `alerts:read`                                                        | any    | [Maintenance windows](maintenance.md): when each is open, and how much it covers now                                                             |
| `create_maintenance_window`, `update_maintenance_window`, `end_maintenance_window`                                            | `alerts:write`                                                       | editor | Hold the notifications of planned work, change a window, or close it now                                                                         |
| `delete_maintenance_window` ⚠                                                                                                 | `alerts:write`                                                       | editor | Delete one                                                                                                                                       |
| `list_summary_reports`, `get_summary_report`                                                                                  | `alerts:read`                                                        | any    | [Reports](reports.md) by email: when each is next due, and how the last one went                                                                 |
| `preview_summary_report`, `get_last_summary_report`                                                                           | `alerts:read` and `checks:read`                                      | any    | What one would say now, or what the last one said and whether it arrived                                                                         |
| `create_summary_report`, `update_summary_report`, `send_summary_report`                                                       | `alerts:write`                                                       | editor | Make one, change it or switch it on, or send it now                                                                                              |
| `delete_summary_report` ⚠                                                                                                     | `alerts:write`                                                       | editor | Delete one                                                                                                                                       |
| `list_notification_provider_types`                                                                                            | `notifications:read`                                                 | any    | Each kind of provider, the fields it takes, and the JSON it posts                                                                                |
| `list_notification_providers`, `get_notification_provider`, `list_notification_logs`                                          | `notifications:read`                                                 | any    | Providers (a viewer never sees their settings, an editor sees secrets as `***`), and what was sent, with what each notification said             |
| `create_notification_provider`, `enable_notification_provider`, `disable_notification_provider`, `test_notification_provider` | `notifications:write`                                                | editor | Add a provider, and send a test through it, marked as one: made-up news, or with `check_id` that check's latest result (needs `checks:read` too) |
| `update_notification_provider` ⚠, `delete_notification_provider` ⚠                                                            | `notifications:write`                                                | editor | Replace a provider's settings, or remove it                                                                                                      |

**Status pages**

| Tool                                                                | Scope                | Role   | Does                                                  |
| ------------------------------------------------------------------- | -------------------- | ------ | ----------------------------------------------------- |
| `list_status_pages`, `get_status_page`                              | `status_pages:read`  | any    | Pages, their groups and the address a person opens    |
| `create_status_page`, `update_status_page`, `set_status_page_items` | `status_pages:write` | editor | Build a page; private unless you ask for a public one |
| `delete_status_page` ⚠                                              | `status_pages:write` | editor | Delete a page                                         |

**Agents and jobs**

| Tool                                                                                                                                                    | Scope                             | Role   | Does                                                                                                                             |
| ------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------- | ------ | -------------------------------------------------------------------------------------------------------------------------------- |
| `list_agents`, `get_agent`                                                                                                                              | `agents:read`                     | any    | Agents, their status and last heartbeat                                                                                          |
| `get_agent_runs`                                                                                                                                        | `agents:read`                     | any    | When an agent ran, and whether each run stopped cleanly or went silent                                                           |
| `get_agent_install`                                                                                                                                     | `agents:read`                     | any    | The compose file that puts an agent on another machine, without a registration key                                               |
| `update_agent`, `approve_agent`, `pause_agent`, `resume_agent`, `disable_agent`, `enable_agent`, `archive_agent`, `restore_agent`, `force_reload_agent` | `agents:write`                    | editor | Name, tag, admit or hold an agent                                                                                                |
| `reject_agent` ⚠, `revoke_agent_key` ⚠                                                                                                                  | `agents:write`                    | editor | Keep an agent out                                                                                                                |
| `delete_agent` ⚠                                                                                                                                        | `agents:write` and `checks:write` | editor | Delete an agent with its checks                                                                                                  |
| `create_agent_key`, `regenerate_agent_key` ⚠                                                                                                            | `agents:admin` and `checks:admin` | editor | Issue an agent's key, shown once                                                                                                 |
| `list_jobs`, `get_job`, `list_job_types`, `get_maintenance_job`                                                                                         | `jobs:read`                       | any    | Network scans and background jobs: `list_jobs` gives a summary of each, filtered by `tag` among others, and `get_job` the result |
| `create_job`                                                                                                                                            | `jobs:write`                      | editor | Queue a scan or discovery on an agent                                                                                            |
| `get_scan_coverage`                                                                                                                                     | `jobs:read` and `checks:read`     | any    | The hosts and open ports a scan found that no check watches                                                                      |
| `create_checks_from_job`                                                                                                                                | `jobs:write` and `checks:write`   | editor | Make checks from a scan's hosts, by a template or one kind; `dry_run` lists them first                                           |
| `cancel_job`, `delete_job` ⚠                                                                                                                            | `jobs:write`                      | editor | Stop a scan that has not finished, or delete one with its result                                                                 |
| `cancel_maintenance_job`                                                                                                                                | `jobs:write`                      | editor | Cancel a queued background job: your own, or any with `checks:admin` as an admin                                                 |

**Administration** (an admin's token; every change needs the family's `admin` scope, which **Full** grants and **Read and write** does not)

| Tool                                                                                        | Scope                     | Does                                                  |
| ------------------------------------------------------------------------------------------- | ------------------------- | ----------------------------------------------------- |
| `list_users`, `get_user`                                                                    | `users:read`              | Who can sign in                                       |
| `create_user`, `update_user`, `unlock_user`, `delete_user` ⚠, `reset_user_password` ⚠       | `users:admin`             | Manage them; never the last active admin, or yourself |
| `list_settings`, `get_setting`                                                              | `settings:read`           | Runtime settings                                      |
| `set_setting`, `reset_setting` ⚠, `create_metrics_token` ⚠                                  | `settings:admin`          | Change them                                           |
| `list_registration_keys`, `get_registration_key`                                            | `registration_keys:read`  | The keys monitoring agents join with (not API tokens) |
| `create_registration_key`, `revoke_registration_key` ⚠                                      | `registration_keys:admin` | Make one, shown once, or end it                       |
| `list_scheduler_jobs`, `get_scheduler_job`, `get_scheduler_job_history`                     | `scheduler:read`          | The server's own recurring jobs                       |
| `run_scheduler_job`, `enable_scheduler_job`, `disable_scheduler_job`, `reset_scheduler_job` | `scheduler:admin`         | Run or hold them                                      |

⚠ marks a tool that deletes something, ends access or replaces a secret. It tells the client so (`destructiveHint`), and most clients then ask their person first. That is the client's choice: what stops an agent is its token's access.

### Prompts

A client lists these for its person to pick (in Claude Code, type `/` and the server's name). Each is a ready-made question that has the assistant call the right tools in the right order. It reads nothing by itself, and is offered to a token that may call every tool it names.

| Prompt                | Takes              | Role   | Asks                                                                                                                   |
| --------------------- | ------------------ | ------ | ---------------------------------------------------------------------------------------------------------------------- |
| `triage_outage`       | `check` (optional) | any    | What is down, since when and why, and whether anybody was told: `fleet_health`, `what_happened`, then `explain_alerts` |
| `morning_report`      | `hours` (24)       | any    | What broke overnight, what still needs a look, and whether the next outage would be told                               |
| `why_was_nobody_told` | `check` (optional) | any    | What kept an outage's notification from going out, and the smallest change that puts it right                          |
| `set_up_email_alerts` |                    | editor | An email provider, a test message and the alerts that use it, asking before each change                                |

Each needs `checks:read`, `agents:read`, `alerts:read` and `notifications:read`, and the last also needs `alerts:write` and `notifications:write`. A **Read only** token has what the first three need, and a **Read and write** one of an editor all four.

### Resources

Documents a client can attach to a conversation, each the JSON its tool answers, under the same scope and role:

| Address                                    | Tool              | What it is                                                     |
| ------------------------------------------ | ----------------- | -------------------------------------------------------------- |
| `luxswirl://fleet-health`                  | `fleet_health`    | What needs a look now                                          |
| `luxswirl://checks/{check_id}`             | `get_check`       | One check: its settings, its health, its success rate          |
| `luxswirl://status-pages/{status_page_id}` | `get_status_page` | One status page: its settings, its items, the address it is at |

The last two are templates: a client fills in the id, which `list_checks` and `list_status_pages` give.

### What it holds to

- **The same rules as the admin API.** A tool takes the same body as its route, under the same role and scope. A viewer reads a check's target, connection string and nameserver as their scheme, host and port alone, and free text with its credentials masked ([Admin API](admin-api.md#checks)).
- **Synthetic checks run code,** so they are an admin's, with a token that grants `checks:admin`, by every tool that could create, change, move or delete one.
- **A bulk change by filter says how many.** The bulk tools take `list_checks`' filters in place of ids, with `expected_count`, the total `count_checks` gives for them. When another number matches, nothing is done. `bulk_delete_checks` takes no `status` filter, since a check's health changes by itself: name those checks by id.
- **A bulk change can be tried first.** The bulk tools and `import_checks` take `dry_run`: the answer says what the call would do to each check and why any is refused, and nothing is changed or queued. It lists the first 200 checks, the refused ones first, and counts them all ([Trying one first](admin-api.md#trying-one-first)).
- **An update says what changes:** its fields go in `changes`, and a call that leaves it out is refused. `tags` in `update_check` replaces the list; `add_tags` and `remove_tags` do not.
- **Short answers.** The tools that return checks take `fields`, the names of the fields to send back; without it they return all of them.
- **Errors name what to do.** A refusal starts `FORBIDDEN:` and names the role or scope it needs; a bad argument, a blocked target or a refused script says what is wrong. An argument a tool does not take is refused by name, with those it does take, and nothing is done.

The admin API's own document, for anything a client would rather call directly, is at `/api/v1/admin/openapi.json` with the same token; `whoami` names it.

## Examples

**What happened overnight?** `what_happened` with `hours: 12` lists the outages and who was told; `explain_alerts` says why nobody was, for one that nobody heard of.

**Why does it keep failing?** `recurring_outages` names the checks that fail on a schedule and at what times, which is where to look for a cron job. For a weekly one, ask for 31 days.

**Every certificate error this week?** `search_failed_results` with `error_kind: tls_error` and `hours: 168`.

**A monthly report for each customer.** Tag their checks `customer:…`, then ask `uptime_report` for `prefix: customer:`.

**Email alerts for everything, through Gmail.** Make an [app password](notifications.md#email-smtp) first, then ask:

> Set up LuxSwirl to email me at me@example.com through Gmail when any check goes down or comes back. My app password is …

The agent reads the Email type's fields (`list_notification_provider_types`), creates the provider and sends a test (`create_notification_provider`, `test_notification_provider`), then makes the alerts to start with (`add_starter_alerts`): any check down, those you add later included, any agent offline, a silent check, an expiring certificate, and LuxSwirl itself. `alerting_health` then says whether anything still stands in the way.

**A check that is right the first time.** Ask the agent to try it before it saves it: `test_check` takes the settings `create_check` does, runs them once on the agent you name and answers with the result. Each try after the first starts at once, so a script or an assertion is put right in seconds, and none of it alerts anybody. `wait_seconds` (45 unless you say, 50 at most) is how long the call waits; a run still open by then is read with `get_check_run`.

**A page grouped by what things are.**

> Tag my switches and routers `network` and my hypervisors `compute`, then build a private status page with a group for each.

`bulk_update_checks` with `add_tags` does the tagging, and `create_status_page` takes a filter group for each tag. A check tagged later appears in its group by itself.

**Add a site.** `get_agent_install` gives the compose file for the new machine; once its agent is approved, a scan and `create_checks_from_job` with a template make its checks. [Add a second site](../guides/second-site.md) goes through it.

**Move an agent's checks to another server.** With an admin's **Full** token on both, `export_checks` on one and `import_checks` on the other. The export holds the checks' passwords, and it passes through the AI client.

## Limits

| Limit           | Value                                                                                                                                                                                                                         |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Calls per token | The admin API's per-token limit (`security.admin_api_rate_limit`, 300 a minute by default), asked before the token is looked up; then `429` with `Retry-After`                                                                |
| Failed tokens   | 10 refused tokens a minute per client address, sent in turn or at once; then `429` until the minute is out. A valid token is never counted, and one the server has let through since it started is let through past the limit |
| Request size    | 1 MiB a request body, whatever length it declares; a larger one gets `413` and runs no tool                                                                                                                                   |
| Calls in flight | 4 requests at once per token, each counted from before its body is read; a fifth gets `429` with `Retry-After: 1`                                                                                                             |
| Names           | 256 characters for a tool's or prompt's name and a message's `id` (which must be text a JSON answer can carry back), 2,048 for a resource's address; a longer one is refused                                                  |

A message that is no call the server can read is refused with a JSON-RPC error that says what is wrong with it: `400` for a body that is not one JSON-RPC message (a list of several included) or that asks for something with no `id`, `200` with the error for a request whose method or arguments are wrong. A notification this version of the protocol does not have is accepted (`202`) and ignored.

If the server stops while a call's audit row is still waiting to be written, the row is written anyway, with its arguments counted (`arguments_not_kept`) rather than kept.

The requests of one token are let in one after another, and one that cannot be let in within 45 seconds gets `429` with `Retry-After: 2`; it has spent one of the token's calls all the same.

The token is checked again once the whole request has arrived, so a token revoked, or a user demoted or disabled, while a client holds its request open does not act with the rights it had. It is checked once more as the call's changes are saved: a call that was still waiting then (for another change to the same agent, say) changes nothing and fails with `The API token was revoked or its user changed while the call ran, so nothing was changed`.

A call with no accepted token gets `401` with a `WWW-Authenticate: Bearer` challenge. It says whether no token was sent or the one sent is not accepted; an unknown, a revoked and an expired token read the same. A registration key is told it is one.

## Audit log

Every call is recorded, whether it succeeded, failed or was refused, a prompt taken (`prompt:triage_outage`) and a resource read (`resource:check`) among them: the tool, the user and token, the arguments with every credential masked, keys included (a check's address by its scheme, host and port alone and any other URL by its scheme and host, a string over 4 KiB cut with its length noted, a call over 128 KiB kept in part, as below, a synthetic script by its size alone; an argument the tool does not have, or one sent in a form it does not take, such as a list sent as text, by its name and size alone), the outcome, why it was refused, how long it took, and the caller's address and client name. Calls are kept 90 days.

| Where                                                  | Who        | What it shows                                                                                                                                                                         |
| ------------------------------------------------------ | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Settings** → **API Activity** → **MCP tool calls**   | Admins     | Every user's calls, filtered by window (1, 7, 30 or 90 days), tool, user, token and outcome (succeeded, failed, denied). The details button opens a call's masked arguments and error |
| **My Account** → **API Activity** → **MCP tool calls** | Every user | The calls made with their own tokens, never anyone else's                                                                                                                             |

A call whose arguments pass 128 KiB is kept in part. Repeats go first, then long texts, then lists inside an entry, so what says which check, agent or page each entry is (its name, id and target) goes last, cut to its first 64 bytes if it must be. What the call itself sets outside any list (an update's `changes`) always shows its first 64 fields and every one that names something, each name whole. About 1,500 entries of an import are named; the rest are counted. A text cut short ends with its length (`... <255 characters>`), and a `<not kept: ...>` note stands where something was left out:

| The note says                     | Which means                                                                                                                                                                                                        |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `1999 repeats`                    | The list named entries more than once: each is shown once                                                                                                                                                          |
| `8400 entries, 336000 characters` | That many more entries, each different, did not fit                                                                                                                                                                |
| `parts of 220 entries`            | That many entries are shown without all they held                                                                                                                                                                  |
| `sha256 5f2c...`                  | The digest of the whole list, as the log masks it, repeats aside: a list that gives the same one is the one sent. A list inside an entry has its own, unless the call is so long that only the list around it does |

To check a list of ids against a digest, write them one a line in lower case and run `LC_ALL=C sort -u ids.txt | sha256sum`: its first 32 digits are the digest.

The tool's response is not kept, only whether it succeeded.

A message refused before any tool ran leaves a row too, and counts against the token's calls as any other. It is kept under the tool, prompt or resource it named when the server has that one, else under its method (`message:tools/call`), `message:unknown` for a method the protocol does not have, or `message:unread` for a body that could not be read at all or was too large. The row says why it was refused (`Not read: The body is not JSON`) and holds nothing of what was sent. The name of a tool that does not exist is kept to its first 100 characters, or by its length alone when it is no name or holds one of LuxSwirl's own keys.

These requests leave no row: one with no accepted token (`401`), one past the token's calls or its requests in flight (`429`), one that is no `POST` (`405`), and one whose client hung up before it was all sent. A request refused for its size (`413`) leaves one.

The server's log holds nothing of a message that was refused, at any level. A line of the MCP library says where in the library it was written and the kind of error (`MCP library: mcp/shared/session.py line 383, ValidationError raised at main.py line 716`). To see who sent what, read the audit log.
