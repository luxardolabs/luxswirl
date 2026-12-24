# LUXSWIRL-657: fixes from the third whole-platform audit

**Before and during the upgrade**

- **Upgrade the server and every agent.** Several fixes need both sides: a check's target could freeze an agent, stop everything it reports, or hide its own outage.
- **Run migrations 030 to 032** (`setup.sh` does it). 032 adds two empty columns, one to the agents table and one to the notification log.
- **Reload Status pages left open in a browser.** Until then their bulk actions, "Select all" among them, are refused.
- **Check `DATABASE__URL` if its password holds an `@`.** Written as it is, it now stops the start with a message that says how to encode it. Such an address could not connect before.

**After the upgrade, look at these**

- **Uptime history that is gone.** Earlier releases deleted hourly and daily history once the check results behind it had expired (90 days by default), on any server that stayed up for a day. With retention under 30 days they also lost the days up to day 30. The upgrade stops it and cannot bring that history back; 90-day uptime fills up again.
- **Checks that lost their tags.** From 2026.11.0 to 2026.12.1, saving a check in the web form deleted its tags. Add them again, first where an alert filters by tag.
- **The agents of Replicate and Distribute checks edited on the web.** The form did not show the tags a check had, so a click in it could drop them, or place the check on every tagged agent.
- **Accounts made on the web with "Account is active" unticked.** They were made active. Disable the ones that should not be.
- **Dependents of a check.** Saving the dependents panel while it was filtered detached the ones it hid.
- **Agents whose edit form was saved.** They hold the default heartbeat and check-sync intervals of that day as their own. Empty the fields to follow the server's again.
- **Certificate alerts renamed on the web.** The form could drop their 1-day and 3-day warnings.

**Checks that can turn red, or stop**

- **A JSON check whose answer is `false`** passed for almost any expected value. It now passes only for `false`.
- **An HTTP or JSON check fails on an answer over 32 MiB unpacked**, a JSON one also when reading it takes over 1 GiB of memory, and **a database check past 16 MiB or 100,000 rows.** Use HEAD for a large download.
- **JSON checks with Verify SSL off** now skip verification; they did not before.
- **An agent can run up to 4 short-lived child processes**, at most 1 GiB each, inside `AGENT_MEM_LIMIT`.
- **A per-agent check limit or watchdog setting takes effect** for the first time. Look at any you stored.
- **Each agent loads its checks once more** after the upgrade.
- **An agent sets a damaged store of unsent results aside** as `pending_reports.db.damaged-<time>` in its reports directory and goes on. It never deletes those files: remove them when you like.

**Alerts**

- **Expect some late alerts just after the upgrade.** An outage still going on that nobody was told of is announced at its next failed result. An outage whose delivery failed for good is tried again after an hour, then hourly while it lasts.
- **A check several agents run is down while any of them fails**, on the dashboard and status pages as in alerts. One may turn Down where it showed Up. A Distribute check keeps its status while it moves between agents.
- **An alert switched on again, or given another kind of trigger, tells of what it finds**: an outage, a silence or an expiring certificate going on is announced again, and the end of one it had told of is told. One not yet delivered to anybody is told once.
- **An alert whose `on_status` has no `"error"` is refused** (`422`). It never worked; stored ones still load.
- **With "notify on recovery" off, the next certificate to expire is announced**; after a renewal it was not. A certificate warning that reached nobody is told late.
- **A disabled or silent parent check no longer mutes the checks that depend on it.**
- **An agent whose clock is slow no longer raises "no data" alerts.**
- **`max_resends` counts for the whole outage**, late announcements included.

**Notification providers**

- **Slack and Discord need a relay or an email address.** They refuse LuxSwirl's own webhook message; the guides said otherwise.
- **Saving refuses what cannot be sent:** recipients separated by semicolons, more than one From address, a URL with no host, the headers `Content-Length` and `Transfer-Encoding`. A stored provider with no usable recipient or host fails each delivery, naming the field; a stored From address keeps sending however it was written.
- **`verify_ssl` is on or off.** A provider that held a CA file's path there uses normal verification now: have the server trust that CA, or turn verification off.
- **Timeouts are whole seconds:** 1 to 60 for webhooks and Home Assistant, 1 to 300 for email. A longer stored one is read as the most allowed. The API refuses a config outside these with a `422`, also one read back and sent unchanged.
- **Notifications a rate limit held back no longer count towards it.** The window is at most a year.
- **An email that some recipients were refused shows as Failed.** The others have it, and it counts as told.

**Checks, import and bulk changes**

- **A `replace` import clears a setting its entry names as `null`**, and keeps one it leaves out. A replace from an export restores the check as it was exported.
- **An entry with a value out of range refuses the whole call** over the admin API and MCP (`422`); the web upload reports that entry alone.
- **Export again the checks you rely on.** An earlier export can hold `"match_mode": "ANY"` for a check that matched as `all`; an import reads it as `any`.
- **A DNS check's nameserver is an IP address.** A DNS-over-HTTPS or DNS-over-TLS address, or a host name, never worked: it is refused on save, clone and import, and a stored one keeps failing, with a clear reason.
- **A new check tag holds no comma**, and a new Replicate or Distribute check must name agents: a selector that can match none is refused.
- **One web bulk action takes at most 10,000 checks.** A bulk update that changed nothing ends `failed`, and a finished job names what it skipped.
- **A new check sent with no retries takes the setting `check.default_retry_attempts`.** It took 2 whatever the setting.

**Agents and jobs**

- **A pending or rejected agent cannot be given a key.** An agent whose key was revoked before its approval registers again, and that new entry is the one to approve.
- **An approval is refused when the agent's tags changed after the page was loaded.** Reload it and read them.
- **Cancelling or deleting a running job stops it** at the agent's next heartbeat, once both sides are upgraded.
- **Jobs stuck in `running` or `assigned` are marked failed** at the first cleanup after the upgrade. An agent runs a job only once the server has answered its start.
- **The stale-agent cleanup keeps an agent whose Replicate or Distribute check a live agent still runs**, and names it under `kept`.

**Settings**

- **Hourly history is kept at least 90 days** (`database.hourly_aggregate_retention_days`); a lower value is refused, and a stored one is treated as 90.
- **Screenshots and traces are kept as long as `database.artifacts_retention_days` says.** They were deleted after 30 days whatever it said, so an install set higher uses more disk.
- **Check Results Retention now shows what the database really keeps.** Where `SERVER__DEFAULT_RETENTION_DAYS` was set, or a 1.0 release's Reset was used, it could say 90 while results were kept for another number of days. The first start puts the real number in the setting and logs it; it deletes nothing and changes nothing about how long results are kept. Look at it after the upgrade and save another number if you want one. `SERVER__DEFAULT_RETENTION_DAYS` is what Reset returns to.
- **Five settings that did nothing are gone** (`404`): `system.metrics_ttl_seconds`, `system.max_history_points`, `system.agent_active_window_minutes`, `job.default_timeout_seconds`, `job.synthetic_timeout_seconds`.

**Dashboard and status pages**

- **Some figures change.** A disabled check is `unknown`, in the admin API and MCP too. Agents that do not report, and the checks of archived agents, are left out of the counts and the 24-hour rate.
- **A status page that leaves checks out reads "No Known Issues"**, not "All Systems Operational", and says some are not shown. A dynamic group past 1,000 checks shows the failing ones first.
- **A public page can be 15 seconds behind.** A group stored as collapsed shows closed. A new page address holds ASCII letters and digits only.

**Admin API, MCP and Prometheus**

- **A token's 300 requests a minute cover the whole admin API**, refused ones included; they were counted for each route. A script that spreads its calls over many routes can meet a `429`.
- **A user holds at most 25 live API tokens.** One who has more keeps them.
- **Every MCP tool refuses an argument it does not know.**
- **Cloning a check that has alerts needs `alerts:write`.**
- **A blocked address, or a clone of a check past a limit, answers `422`**, not `400`.
- **The same check listed twice on a status page is refused.**
- **The MCP activity record no longer shows URL paths**, which can hold a token.
- **A script that sends `HX-Request` to the web pages** gets a `204` with `HX-Redirect` where it got a `307`.
- **`luxswirl_agent_checks_executed_total`, `_succeeded_total` and `_failed_total` are the agent's own totals.** They were far too high. They drop once at the upgrade, and restart with the agent; their `_created` samples are gone.
- **`luxswirl_check_http_status_code` has one series a check**, its last status. The series of a removed or renamed agent or check go at the next scrape.
