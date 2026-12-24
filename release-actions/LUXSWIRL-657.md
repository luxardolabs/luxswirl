# LUXSWIRL-657: fixes from the third whole-platform audit

**Before and during the upgrade**

- **Upgrade the server and every agent.** One fix is on each side: a check's target could freeze an agent with a small packed answer, and a provider setting could freeze the server.
- **Run migration 032** (`setup.sh` does it): it adds two empty columns, one to the agents table and one to the notification log.
- **Look for checks that lost their tags.** From 2026.11.0 to 2026.12.1, saving a check in the web form deleted its tags. The upgrade stops it and cannot bring them back: add them again, first where an alert filters by tag.
- **Look at the agents of Replicate and Distribute checks edited on the web.** The form did not show the tags a check had, so a click in it could drop them, or place the check on every tagged agent.

**Alerts**

- **Expect some late alerts just after the upgrade.** An outage still going on that nobody was told of is announced at its next failed result. An outage whose delivery failed for good is tried again after an hour, then hourly while it lasts.
- **A check several agents run is down while any of them fails**, on the dashboard and status pages as in alerts. One may turn Down where it showed Up. A Distribute check keeps its status while it moves between agents.
- **A disabled or silent parent check no longer mutes the checks that depend on it.**
- **An agent whose clock is slow no longer raises "no data" alerts.**
- **`max_resends` counts for the whole outage**, late announcements included.
- **An endpoint that takes a notification and then drops the connection** counts as not told, and may be sent it again each hour while the outage lasts.

**Notification providers**

- **`verify_ssl` is on or off.** A provider that held a CA file's path there uses normal verification now: have the server trust that CA, or turn verification off.
- **Timeouts are whole seconds:** 1 to 60 for webhooks and Home Assistant, 1 to 300 for email. A longer stored one is read as the most allowed. An address holds no line break. The API refuses a config outside these with a `422`, also one read back and sent unchanged.
- **Notifications a rate limit held back no longer count towards it.** The window is at most a year.
- **An email that some recipients were refused shows as Failed.** The others have it, and it counts as told.

**Checks and agents**

- **An HTTP or JSON check fails on an answer over 32 MiB unpacked.** Use HEAD for a large download. An answer of several gzip members is read whole, so its size can grow.
- **A new check sent with no retries takes the setting `check.default_retry_attempts`.** It took 2 whatever the setting.
- **A pending or rejected agent cannot be given a key.** An agent whose key was revoked before its approval registers again, and that new entry is the one to approve.
- **The stale-agent cleanup keeps an agent whose Replicate or Distribute check a live agent still runs**, and names it under `kept`.

**Import and bulk changes**

- **A `replace` import keeps what an entry leaves out.** Send `null` to clear tags or a description. An entry with `"uses_agent_interval": false` and no interval gives a check that had none of its own 60 seconds.
- **An entry with a value out of range refuses the whole call** over the admin API and MCP (`422`); the web upload reports that entry alone.
- **`match_mode` is read in any case.** An export that holds `"ANY"` imports as `any`; the stored check matched as `all`.
- **A bulk update that changed nothing ends `failed`.**

**Admin API, MCP and Prometheus**

- **A token's 300 requests a minute cover the whole admin API**, refused ones included; they were counted for each route. A script that spreads its calls over many routes can meet a `429`.
- **MCP refuses an argument it does not know** when it rejects, pauses or disables an agent.
- **The MCP activity record no longer shows URL paths**, which can hold a token.
- **`luxswirl_agent_checks_executed_total`, `_succeeded_total` and `_failed_total` are the agent's own totals.** They were far too high. They drop once at the upgrade, and restart with the agent; their `_created` samples are gone.
- **`luxswirl_check_http_status_code` has one series a check**, its last status. The series of a removed or renamed agent or check go at the next scrape.
