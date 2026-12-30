# Health Checks

Health checks are the core monitoring configurations in LuxSwirl. Each check defines what to monitor (target), how to monitor it (check type), how often to run (interval), and where to run it (agent assignment), plus validation rules and optional alerts. LuxSwirl supports 8 check types that agents run, covering network, application, database, and synthetic monitoring, and [heartbeats](heartbeats.md), for backups and scheduled jobs that no agent can look at. Checks are stored centrally; agents pull their assigned checks on each sync, run them on interval, report results to the server, which stores them in TimescaleDB and evaluates alerts.

**Access:** **Checks** in the sidebar, or `/checks`.

A check has three states: **Enabled** (actively running and reporting), **Disabled** (configured but not executing), and Paused (reserved; not currently used in the UI).

______________________________________________________________________

## Universal fields

These apply to every check type:

| Field              | Required | Default | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ------------------ | -------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Display Name**   | Yes      | target  | Human-readable name, one of a kind among the agent's checks; falls back to the target if blank. Use descriptive names                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Check Type**     | Yes      | —       | One of the 8 types below. **Immutable** — to change type, delete and recreate. The rest of the form adapts to the type                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Target**         | Yes      | —       | What to monitor; format depends on type (see each type)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| **Interval (s)**   | Yes      | 60      | 1–86400 (1s to 24h). Lower = more frequent = more results and database load. Recommended: 60s production, 300s non-critical                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **Timeout (s)**    | Yes      | 10      | 1–300; must be less than the interval (the check must finish before the next run). Global default in Settings → Checks                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Retries**        | Yes      | 2       | 0–10. A failed attempt is tried again up to N times, the retry interval (default 30s) apart, and the run reports once: a check that recovers on a retry records one success, with the attempt count in its metrics. The timeout applies to each attempt, and a retry only starts if it can end before the next scheduled run, an attempt being expected to last its timeout. So a 60s check with a 30s retry interval gets one retry when its timeout is under 15s, and none at 15s or more, where a timed-out attempt, the wait and a second attempt fill the minute. The form says how many of the retries its values leave room for. The result carries the time the run started. Reduces false alarms from transient issues |
| **Latency limits** | No       | none    | Milliseconds, 1 to 300,000. See [Latency limits](#latency-limits)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Resend after**   | No       | blank   | 1–100 (**Resend Notification After**, `resend_notification_after`). Failures in a row since the last notification after which a Status Change alert sends it again. See [A check's own resends](alerts.md#a-checks-own-resends)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Tags**           | No       | —       | Labels (e.g. `critical`, `api`), up to 100 of at most 100 characters each, none holding a comma; agent tags also apply to its checks. Used in dashboard and checks-page filters                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Alert Rule**     | No       | —       | Attach a configured alert (or "No Alert"); the same alert can cover many checks. A global alert is ticked, since it covers every check its filters match; untick it to switch it off for this one. Alerts are configured in Settings → Alerts                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **Enabled**        | No       | true    | Uncheck to create a check without running it yet (prepare now, enable later)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

### Agent assignment

| Mode                 | Behavior                                                                                                                                                                     | Use for                                                                                                                           |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| **Manual** (default) | Pick one approved agent from a dropdown to run the check                                                                                                                     | A check that must run from a specific location (datacenter-specific monitoring)                                                   |
| **Replicate**        | Configure a tag selector; the check runs on **every** matching agent, independently — you get one result series per agent — and new matching agents pick it up automatically | Multi-region / multi-vantage monitoring — probe an external API from every region to compare latency and catch regional outages   |
| **Distribute**       | Configure a tag selector; the check is assigned to exactly **one** agent from the matching pool, chosen deterministically by hash; if the pool changes, the hash re-maps it  | Sharing a large monitoring workload evenly across a fleet (load spread + basic HA) rather than running every check on every agent |

Editing a check keeps its agent selector until the tags or the ALL/ANY switch are changed, and changing the mode keeps it too, to Manual and back included. A check whose agents were chosen by name (`agent_ids`, over the API or an import) shows those names; **Choose agents by tag instead** replaces them. A check stored with no selector says that nothing runs it, and stays so until **Choose agents by tag** is used; its clone is refused without one. With no tags chosen, ALL matches every agent that has a tag, and ANY matches none, so a new check or a clone under ANY needs a tag. A clone of a manual check has no selector. **HTTP Bulk Import** makes manual checks, so its form offers no assignment mode.

### Latency limits

A check can carry two limits of its own, in the form's Advanced Settings:

- **Degraded Over** (`latency_warn_ms`): slower than this, the check stays up and is shown as **Degraded**, in amber, on the dashboard, in its panel and on status pages. Its uptime, its outages and the checks that depend on it go on as for any check that is up. It is judged by the slowest of the latest results of the agents that run it now, so one slow agent of several is enough.
- **Down Over** (`latency_fail_ms`): slower than this, the run fails, with the error "Answered in 812.4 ms, over its limit of 500 ms" and the kind `latency_limit`. It is a failure like any other: retried, counted against uptime and told by a status alert. It needs an agent that knows the limit; a save names the agents to update first.

With both, the first is below the second. To be told of a degraded check, set a [Latency Threshold alert](alerts.md#latency-threshold) to each check's own limit.

The edit form names the check's agent and does not change it: select the check in the checks list and use **Modify** to move it. A setting the check has none of (made over the API, say) shows what its agent uses instead, such as status 200 or a 5 second timeout, and is stored only once it is changed. Emptying **Timeout** or **Max Retries** clears it to what the agent uses (5 seconds, no retry), and emptying **Retry Interval** puts it back to 30 seconds.

A check's name is its own on each agent it runs on. Two checks one agent owns never share a name, and a replicate or distribute check is refused when an agent it would run on already runs a check of its name, type and target host, since the two would report as one metrics series. That is judged when the check is made, edited or moved; an agent that joins the pool later is not judged.

A check's agent must be one that takes checks: active, paused or disabled. Creating, cloning, importing or moving a check onto a pending, rejected or archived agent is refused (`422`, "Agent <name> is archived: it takes no checks"), by every path: the web forms, bulk modify, the admin API, MCP and jobs. A check already on an archived agent stays there and does not run; its edit form shows that agent, labelled archived, and saving it keeps it there. Restore the agent, or move the check with **Modify**, to run it again.

### Depends On (alert dependency)

Set a **parent** check to suppress this check's alerts while the parent is failing — one alert for the root cause instead of an alert storm from every downstream check. The parent can have a parent of its own, so a site is drawn as it is built: switch → hypervisor → VM → service.

- **Eligible parents:** any check but itself, one that depends on it (at any distance), and a [heartbeat](heartbeats.md). A chain holds at most 8 checks: a parent that would make a longer one is not offered, and is refused (`422`) by the admin API and AI assistants.
- **Cross-agent:** allowed — the parent can run on a different agent (e.g. a firewall agent pings the gateway, LAN-side agents point their device checks at it).
- **Behavior:** while the parent, or any check above it, is down, notifications for this check are written to the notification log as `suppressed` with the reason "Suppressed: parent check '\<name>' is down" (or "'\<name>', which it depends on through '\<parent>', is down") instead of being delivered. One that is still failing at its next result after every check above is back is told then. A parent that passes on a retry was failing until that attempt, so it is back from then on, not from when its run began. One that keeps coming back and failing again does not hold a check for ever: once it has come back before three results of the check's one run of failures, the check is told. A parent is down while any agent that runs it now has a recent failing latest result; one that is disabled or stopped reporting suppresses nothing itself, and a check above it that is down still does (see [Alerts → Dependency suppression](alerts.md#dependency-suppression)).
- **Deleting a parent:** the checks that depended on it move up to its own parent, or to the nearest check above that stays when several are deleted at once; those of a check with no parent depend on nothing afterwards. It is so for a single and a bulk delete, and for checks deleted with their agent. The delete confirmation says how many move, and where to.
- **Agents:** an agent can depend on a check too, so that its Agent Offline alert waits while its site's link is down (see [Agents → Depends On](agents.md#depends-on)).
- **Caveat:** the parent must be monitored well enough to detect its own failure, and as soon as its dependents: one that waits for a retry says that it is down only after it, so give the dependents' alert more than one failure in a row, or the parent no retries. If the parent's check stays "up" while its real upstream dies, this check still alerts independently.

Two ways to configure dependencies:

- **Bottom-up (one check at a time):** open a check's edit form and pick its parent from the **Depends On** dropdown (grouped by agent; "None" is the default). Best when adding a single new check.
- **Top-down (bulk-assign children to a parent):** open the **parent** check's detail panel and click the `↓ Add dependents` chip in the header. A side panel lists every eligible child with filters (type, agent, tag, and free-text search across name and target), checkboxes pre-checked for current children, "Select all visible" / "Clear all", and one "Save dependents". Saving changes only the checks listed: a dependent it does not list stays attached, and the panel counts those ("Not listed here, and kept"): one the filters hide, or, for an editor, a synthetic check, whose dependency only an admin changes. The classic workflow: create the "gateway-ping" check, then on its detail panel filter `type=ping`, search `192.168.1.`, Select all visible, save — 100 device checks adopt the parent in one click. A check that depends on another one now says so in the list: ticking it moves it here, with everything that depends on it.

A [heartbeat](heartbeats.md#when-the-jobs-host-is-down) sets its parent in its own form: the panel names those that depend on the check, and saving it leaves them as they are.

**Indicators:** the detail panel shows an `↑ Depends on: <name>` pill, and one for each check above it, each with a green/red/gray dot for its current state (click one to open it), and a clickable `↓ N dependent(s) (M in all)` chip showing blast radius before you pause or delete the check: how many depend on it, and how many with those that depend on them.

> **Example:** 100 device pings inside a LAN, all set to depend on one "gateway ping". The gateway dies → one alert for the gateway and 100 suppression-log entries, instead of 100 emails.

______________________________________________________________________

## Check types

### 1. Ping

ICMP ping to test network connectivity and latency. **Use for:** verifying a server/device is online, measuring latency, monitoring route changes, testing firewall rules.

**Fields:**

- **Target** (required): hostname or IP — **no** `http://`/`https://` (✅ `example.com`, `192.168.1.1`).
- **Timeout** (required, default 1s), **Retries** (required, default 2).

**Succeeds** if at least one packet replies within the timeout (packet loss < 100%). **Reports** the round-trip latency and packet loss of the one packet each attempt sends. **Common issues:** "ping failed" (target unreachable, ICMP blocked by firewall, wrong hostname); high packet loss (congestion or unstable connection); timeout (distant target or path issue).

```
Display Name: Production Server Ping
Type: ping     Target: prod-server-01.example.com
Interval: 60s  Timeout: 2s  Retries: 2
```

### 2. HTTP / HTTPS

Monitor web endpoints, APIs, and HTTP services by the status they answer and what their page holds. **Use for:** API health checks, website availability, telling a site from a login, firewall or maintenance page that also answers 200, SSL-certificate expiry tracking, response-time monitoring. To check a value in a JSON answer, use a [JSON](#4-json) check.

**Fields:**

- **Target** (required): full URL including protocol (✅ `https://api.example.com/health`; ❌ `example.com`).

- **Method** (optional, default GET): GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS, TRACE or CONNECT; an import file takes them in any case. Anything else is refused.

- **Expected Status** (optional, default 200): one status, or every status the check passes on, separated by commas: `200, 401`. `2xx` is any status from 200 to 299, and codes and classes mix (`2xx, 401`), up to 20. A JSON check takes the same. A redirect is followed, so the status judged is the last answer's.

  Several statuses need an agent that can judge them. While an agent that would run the check is too old, setting them is refused and the message names the agents to update. An agent that comes to the check later (a new tag, an older version put back) is not sent it until it is updated: the other agents its selector matches run it, and with none that can, nothing does, which a No Data alert tells you.

- **Page Assertions** (optional): what the page must hold, at most 20, described [below](#page-assertions).

- **Verify SSL** (optional): the create form pre-checks this, so new HTTP/JSON checks verify SSL by default. The global `check.default_verify_ssl` setting (Settings → Checks) ships seeded **false** — it's the form that defaults a new check to on, not the global setting. Uncheck to allow self-signed certs (not recommended for production).

The request is sent with no body and no headers of your own, and redirects (301, 302, ...) are always followed. To be told of a slow answer, use a [Latency Threshold alert](alerts.md).

#### Headers, body and address

HTTP and JSON checks can say more than a plain request does.

| Field          | API name     | Notes                                                                                                                                                                      |
| -------------- | ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Headers**    | `headers`    | One a line in the form (`Authorization: Bearer ...`), an object in the API. At most 50. `Host`, `Content-Length` and the connection's own headers are the agent's to write |
| **Body**       | `body`       | Sent with POST, PUT, PATCH or DELETE, at most 65,536 characters. Set its `Content-Type` as a header; a JSON check sends `application/json` when none is set                |
| **Connect to** | `connect_to` | An address and port (`10.0.0.5:443`, `[2001:db8::5]:443`) to connect to in place of the target's name, as `curl --resolve` does                                            |

**Credentials.** Header values and the body are encrypted at rest. Editors read them, viewers are shown that they are there and nothing more, and an [export](import-export.md) leaves them out unless asked. A value can be a [secret](secrets.md), which no one reads back: `Authorization: Bearer {{secret:home-assistant}}`. In a JSON or form body, the secret is escaped as that needs.

**Redirects.** The headers are sent to the target's own address, and to the same host moved from `http` to `https`. A redirect to any other address is followed without them. One that would take the body there, or a request that carries a secret, is not followed: the check fails and says so. Give the address it ends at as the target.

**What takes precedence.** An `Authorization` header is sent as written, whatever user the target's URL names. A `Cookie` header is sent on each redirect the headers go along with, and a cookie an answer sets replaces the header's own of that name. A check that uses a secret sends no `Range`, `If-Range` or `Accept-Encoding` of its own: the secret could not be found in such an answer to hide it.

**A body** is sent exactly as typed, a line break at its end included, as Elasticsearch's `_bulk` needs.

**Connecting elsewhere.** With **Connect to**, the agent dials that address and still asks for the target by name: the `Host` header, the TLS name and the certificate check all keep it. Use it to test an origin behind a CDN, or a site whose public address the agent cannot reach from inside its own network. The certificate shown, and its expiry, are the ones that address presents. The address is held to the same network rules as a target. A redirect to another address is looked up as usual.

An agent of an earlier release cannot send these, so a check that has one is refused while such an agent would run it, and is never sent to it.

#### What a check calls itself

A site can tell LuxSwirl's visits from its visitors' by the user agent. `<version>` is the agent's own.

| Check          | `User-Agent`                                                                                                |
| -------------- | ----------------------------------------------------------------------------------------------------------- |
| **HTTP, JSON** | `LuxSwirl/<version>`, unless the check's headers set one                                                    |
| **Synthetic**  | The browser's own with ` LuxSwirl/<version>` at its end: `Mozilla/5.0 ... Safari/537.36 LuxSwirl/<version>` |

A header the check sets goes to the target's own address, as all its headers do: a redirect elsewhere is asked as `LuxSwirl/<version>`. Three things keep the browser's plain user agent: a browser context that a script opens for itself (unless the script gives it one), the request for a service worker's script, and a shared worker.

**Leaving the checks out of a site's statistics.** Match `LuxSwirl/` anywhere in the user agent, never the version, which changes with each release:

- **nginx's access log**, which log analysers read:

  ```nginx
  map $http_user_agent $counted {
      default       1;
      "~LuxSwirl/"  0;
  }
  access_log /var/log/nginx/access.log combined if=$counted;
  ```

- **A script in the page**, which a synthetic check's browser runs: load it only when `!navigator.userAgent.includes("LuxSwirl/")`.

- **Matomo:** add `LuxSwirl/` to its list of excluded user agents.

Anybody can send this name, so use it for statistics, never to let a request in. A site or firewall that answers only the user agents it knows must be told of this one, or the check fails, usually with a 403.

#### Page assertions

A page can answer 200 and be the wrong one: a firewall's block page, a login form, a maintenance notice. Each assertion says something of the page's **Title** or **Body**, and every one must hold, beside the status, or the check fails.

| Operator             | Holds when                                                       |
| -------------------- | ---------------------------------------------------------------- |
| **contains**         | The text is in it                                                |
| **does not contain** | The text is not in it                                            |
| **matches regex**    | The Python regular expression is found anywhere in it (`v\d+\.`) |

Upper and lower case count; a regular expression that starts with `(?i)` ignores them. A failure names each assertion that does not hold by its place in the list: `Assertion 2: the title does not contain "Shop": it is "Access denied"`. Editors, admins and an alert's recipients read that text; a viewer reads `Response did not match what the check expects`.

What is read:

- **The last answer**, after any redirects, whatever its status.
- **The title** is the page's first `<title>`, as a browser shows it: `Fish &amp; Chips` in the page is `Fish & Chips`, line breaks and runs of spaces are one space, and it is cut at 4,096 characters. A page with none holds nothing in it.
- **The body** is the text as sent, markup included: `&amp;` stays `&amp;`, and what a script would add to the page is not there. To see a page as a browser draws it, use a [synthetic](#8-synthetic) check.
- **The charset** is the one the answer's headers name, else the one the page declares in its `<meta>`, else UTF-8. Bytes it cannot read are replaced.
- **An empty body** contains nothing, so a `does not contain` holds on it. Beside each `does not contain`, assert something the right page does contain.

An answer to `HEAD` has no body, so a `HEAD` check takes no assertions. Past the size limit below, the check fails before any is judged.

Assertions need an agent of this release or later: while an agent that would run the check is too old, setting them is refused and the message names it, and a check with some is never sent to such an agent. If the server is put back to a release from before them, they stay stored but are not judged, and the check passes on its status alone until the server is upgraded again.

**Response size.** The agent reads at most **32 MiB** of an answer, counted as decompressed, for HTTP and JSON checks alike. A compressed answer is also refused when what any one of its layers unpacks to is larger. Past the limit the check fails with "The response is larger than 32 MiB": point it at a status endpoint rather than a download, or use the `HEAD` method.

**Keeping a failed answer.** What a page said often explains why it failed. **Keep Failed Answers**, in the form's Advanced Settings (`keep_failed_answer` in the API and imports), stores the first 4 KB of the answer each time the check fails, for HTTP and JSON checks alike. It is off until an editor switches it on, check by check, because an answer can hold personal data or a credential:

- It is stored **unencrypted** in the database, and so in its backups, for as long as raw results are (90 days unless `database.retention_days` says otherwise). An agent that cannot reach the server also holds it, unencrypted, in its queue of unsent results. Switching it off stores no more, and leaves what is there until it ages out.
- Editors and admins read it: in the check's detail panel (**Last Failed Answer**, the newest in the range shown) and as `response_data` of a result in the [admin API](admin-api.md) and MCP. A viewer never does, and no alert, export, metric or status page carries it.
- A check that passes keeps nothing, and neither does one that got no answer, timed out, or got one past the size limit. An agent from before this release keeps none.

**Costly queries.** A JSON query or a regular expression that could run long, or one over a large answer, runs in a separate process on the agent, which is ended at the check's timeout, so it never holds up the agent's other checks. At most four run at once, and at most two for one target host, so one slow target never holds up the checks of the others; a check waiting for its turn is still held to its own timeout. One that needs more than 1 GiB of memory fails the check with "The response takes over 1024 MiB of memory to read".

**Succeeds** when the status matches, every assertion holds, the response arrives within the timeout, and it is within the size limit. **Reports** latency, status code, response size, and — for HTTPS — SSL certificate info (subject, issuer, expiration date, days until expiry, expiring/expired warnings), which feed SSL-expiry alerts. **Common issues:** SSL errors (expired/mismatched/self-signed cert), timeout, wrong status code.

```
Display Name: Production API Health
Type: http     Target: https://api.example.com/health
Method: GET    Expected Status: 200
Interval: 60s  Timeout: 5s
```

### 3. TCP

Test TCP port connectivity: the check opens a connection and closes it, sending nothing. **Use for:** database connectivity (without running queries), service-port availability (Redis, Memcached…), mail and other service ports (SMTP, POP3…), firewall validation.

**Fields:**

- **Target** (required): `host:port`, no protocol: `redis.example.com:6379`, `192.168.1.100:5432`. An IPv6 address goes in brackets: `[2001:db8::1]:443`. A target with no port (1–65535) is refused.
- **Port** (admin API, MCP and import files only): `port` sent beside a target without one is stored in the target. A `port` that differs from the one the target names is refused.
- **TLS** (`tls` in the API and import files, off unless set): finish a TLS handshake once connected, and report the certificate.
- **Timeout** (required, default 2s), **Retries** (required, default 2).

**Watching a certificate that is not on a website.** With **TLS** on, a tcp check reports the certificate the port presents as an https check does, so its panel shows the expiry and an [SSL Certificate Expiry](alerts.md#ssl-certificate-expiry) alert warns of it. Use it for MQTT over TLS (8883), LDAPS (636), IMAPS (993), a backup server's port, and any other that speaks TLS from the first byte.

- The certificate is read, not verified. A self-signed one passes, and an expired one does too: the check says the port answers TLS, and the alert says the certificate needs renewing.
- The host name in the target is the one asked for. A target that is an IP address asks for none, and gets the port's default certificate.
- A port that does not complete the handshake just inside the check's timeout fails the check, saying why. So does one that insists on a client certificate, on TLS 1.2, one that offers only TLS 1.0 or 1.1, and one whose certificate cannot be read.
- A port that starts in plain text and upgrades (STARTTLS: SMTP on 587, IMAP on 143) is not covered.
- It needs an agent of this release or later. An older one is refused by name.

**A port that speaks HTTPS**, whatever its number, can be watched with an HTTP check on its address: `https://proxmox.example.com:8006`, with SSL verification off for a self-signed certificate. It reports the certificate too, and sees the page behind it.

**Succeeds** when the TCP connection establishes and, with TLS on, its handshake completes. **Reports** the time the connection took to open (the handshake alone, as the agent's kernel measured it). Looking up a host name is not in the latency: the result's metrics hold it as `tcp.lookup_ms`. **Common issues:** connection refused (port not listening or firewall), timeout. An open port does not prove the service behind it answers: use a MySQL, PostgreSQL or HTTP check where one fits.

```
Display Name: Redis Availability
Type: tcp      Target: redis.example.com:6379
Interval: 30s  Timeout: 2s
```

### 4. JSON

An HTTP check with JSON-response validation using JSONata queries (Uptime Kuma compatible). **Use for:** API endpoint validation, JSON structure/value checks, nested-field checking, array filtering and counting, complex path queries.

**Fields:**

- **Target** (required): full URL (same as HTTP). **Method** (optional, default GET).
- The request carries `Content-Type: application/json` unless the check sets another, and the [headers and body](#headers-body-and-address) you give it.
- **JSON Path**: a JSONata query expression (examples below).
- **Expected Value**: the text the query's result must equal, written without quotes (`ok`, `200`, `true`), as follows. The two go together, and are left blank when assertions alone judge the answer.
- **Assertions** (optional): several queries, each with a comparison of its own, described [below](#json-assertions).
- **Verify SSL** (optional): create form pre-checks it; the global `check.default_verify_ssl` setting is seeded false.

| The query's result                   | Equals                                                                                            |
| ------------------------------------ | ------------------------------------------------------------------------------------------------- |
| Text                                 | The same text, case-sensitive: `ok`                                                               |
| `true` or `false`                    | Its own name alone, in any case: `true`, `false`. Never `1`, `0` or another word                  |
| A number                             | The same number: `200`, `0.5`. A whole number is written without a decimal point (`3`, not `3.0`) |
| `null`, or a path that finds nothing | Nothing: the check fails                                                                          |
| An array or an object                | Nothing: make it a value with a function, such as `$count(...)` or `$join(...)`                   |

Equality is the only comparison the expected value makes. For any other, use an assertion, or put it in the query and expect `true`: `queue.depth < 100`, `$contains(status, "ok")`, `$not(maintenance)`.

**JSONata query examples:**

```javascript
data.status                              // simple field → "ok"
data.users[0].name                       // array index → "John"
printers."printer.example.com".status    // quoted key (dots in the key) → "online"
printers.*.status                        // wildcard → ["online", "offline", "online"]
printers[status="online"]                // filter → array of online printers
$count(printers)                         // count function → 3
$sum(orders.*.total)                     // sum function → 1250.50
users[age > 18 and status="active"]      // predicate → array of adult active users
```

#### JSON assertions

Each assertion is a JSONata query, a comparison and a value, at most 20 on a check, and every one must hold. A failure names each that does not, by its place in the list, with what was found: `Assertion 2: queue.depth is not under 100: found 250`.

| Comparison         | `op`        | Holds when the query finds                                                            |
| ------------------ | ----------- | ------------------------------------------------------------------------------------- |
| **equals**         | `eq`        | The value, compared as the type found: `5` equals `5` and `"5"`, `true` equals `true` |
| **does not equal** | `ne`        | Something else: one value, not a list                                                 |
| **exists**         | `exists`    | Anything, a `null` or an empty list included                                          |
| **is not empty**   | `not_empty` | Anything but `null`, `""`, `[]` and `{}`                                              |
| **is over**        | `gt`        | A larger number, or a text that reads as one (`"12.5"`)                               |
| **is under**       | `lt`        | A smaller one                                                                         |
| **is between**     | `between`   | A number from the lower to the higher, both included: `1, 10` (`[1, 10]` in the API)  |
| **contains**       | `contains`  | A text that holds the value, or a list that has it as an item                         |
| **matches regex**  | `matches`   | A text, or a number, in which the Python regular expression is found                  |
| **is newer than**  | `age_lt`    | A time less than this long ago: `90s`, `10m`, `2h`, `1d`                              |

A query that finds nothing fails every comparison, `does not equal` too, so a misspelt path never passes. One that works something out of it can: `$count(jobs)` is 0 when there is no `jobs`, and `jobs.state = "failed"` is `false`. Beside such a query, assert that `jobs` **exists**. A list or an object equals nothing and differs from nothing, so both comparisons fail on it: use `$count(...)`, or a query that picks one item.

A failure quotes at most 200 characters of a text, and of a list or an object only its size. Editors, admins and an alert's recipients read it; a viewer reads `Response did not match what the check expects`. A query that does not parse is found when the check runs, not when it is saved. A number of over 300 digits matches no regular expression.

They need an agent that can judge them, as [page assertions](#page-assertions) do, and are not judged by a server put back to a release from before them; a check with no JSON path then fails.

#### How old the data is

A service can answer while the data behind it stopped arriving. **is newer than** catches it: `readings[-1].time` newer than `10m`, or `$max(readings.$toMillis(time))` for the newest of a list in no order.

It reads a time in ISO 8601 (one that names no zone is taken as UTC), and Unix seconds or milliseconds, as a number or as text. One it cannot read fails, saying so. So does one over 5 minutes ahead of the agent's clock: it is in another zone than it says, or a clock is wrong, and it would look fresh for as long.

The single query can ask the same on any agent, with the expected value `true`; a failure then says only that `true` was expected:

```javascript
$millis() - $toMillis(updated_at) < 600000       // an ISO 8601 time, under 10 minutes old
$millis() - updated_at * 1000 < 600000           // Unix seconds
```

**Succeeds** when the status is one the check expects, the body is valid JSON, every query runs without error, the single query's result equals the expected value, and every assertion holds. **Reports** what an HTTP check does (latency, status code, response size and, for HTTPS, the certificate, which feeds SSL-expiry alerts), whether it passes or fails, and on a failure the value found. A query that uses up the timeout leaves none of them. **Common issues:** invalid JSON, query syntax error or missing path, value mismatch. Queries can be copied directly from Uptime Kuma — full JSONata is supported; test at <https://try.jsonata.org>.

```
Display Name: API Status Check
Type: json     Target: https://api.example.com/status   Method: GET
JSON Path: data.health.status    Expected Value: healthy
Interval: 60s
```

### 5. DNS

Validate DNS resolution and record values. **Use for:** DNS-server availability, record-correctness validation, propagation monitoring, TTL verification, authoritative-nameserver checks.

**Fields:**

- **Target** (required): the domain to query (e.g. `example.com`, `_dmarc.example.com`).
- **Record Type** (required): A, AAAA, CNAME, MX, TXT, NS, PTR, SOA, SRV, CAA.
- **Nameserver** (optional, default `1.1.1.1`): the IP address of the DNS server to query (`1.1.1.1` Cloudflare, `8.8.8.8` Google, or your own). A name, or a DNS-over-HTTPS or DNS-over-TLS URL, is refused: agents ask over plain DNS only. A check stored with one is still edited, and fails with an error that says so until it is given an address. **Port** (optional, default 53).
- **Expect Value** (optional): at least one returned record must contain this text, in any case (e.g. A record `93.184.216.34`, TXT `v=spf1 include:_spf.example.com ~all`).
- **Timeout** (required, default 5s), **Retries** (required, default 2).

| Type      | Purpose                | Example value                         |
| --------- | ---------------------- | ------------------------------------- |
| **A**     | IPv4 address           | `93.184.216.34`                       |
| **AAAA**  | IPv6 address           | `2606:2800:220:1:248:1893:25c8:1946`  |
| **CNAME** | Canonical name (alias) | `example.com.`                        |
| **MX**    | Mail exchange          | `10 mail.example.com.`                |
| **TXT**   | Text record            | `v=spf1 include:_spf.google.com ~all` |
| **NS**    | Nameserver             | `ns1.example.com.`                    |
| **PTR**   | Reverse DNS lookup     | `example.com.`                        |
| **SOA**   | Start of authority     | serial/refresh/retry/…                |
| **SRV**   | Service locator        | `10 60 5060 sipserver.example.com.`   |
| **CAA**   | CA authorization       | `0 issue "letsencrypt.org"`           |

A TXT record split into several strings (any record over 255 bytes) is read as one value, its strings joined with nothing between, as SPF and DKIM read them; a byte that is not UTF-8 shows as its escape (`\xff`).

**Succeeds** when the query returns ≥1 record (and one contains the expect value, if set). **Reports** latency, the returned records and count, TTL, the authoritative flag, and (for CNAME) the canonical name. **Common issues:** NXDOMAIN (domain doesn't exist), no records of that type, timeout, value mismatch.

```
Display Name: Primary DNS A Record
Type: dns      Target: example.com   Record Type: A
Nameserver: 1.1.1.1   Expect Value: 93.184.216.34   Interval: 300s
```

### 6. MySQL

Test MySQL/MariaDB connectivity and execute a query. **Use for:** database availability, query performance, data validation, connection-pool and replication-lag health.

**Fields:**

- **Target / Connection String** (required): `mysql://username:password@hostname:port/database` (port defaults to 3306). Add `?ssl=true` for TLS: the server's certificate is verified against the agent's CA store and the host name, and a server that offers no TLS is refused before the login is sent (`?ssl=false`, or no `ssl`, connects in plain text). `ssl`, in lower case and once, is the only option the check reads: any other (`?SSL=true`, `?ssl-mode=REQUIRED`, `?sslmode=require`, `?charset=...`), anything after a `#`, or TLS asked for with another separator (`/db&ssl=true`), is refused when saved, and a check saved with one by an earlier release fails, saying so, before it connects. The user name and password are used exactly as written, with no percent-decoding (`%40` stays `%40`), so a password holding `/`, `?` or `#` cannot be written in this URL. The URL needs its `//` and holds no control character, or it is refused when saved and each time the check runs.
- **Query** (optional, default `SELECT 1`): use read-only `SELECT`s — e.g. `SELECT COUNT(*) FROM users WHERE active = 1`, `SHOW STATUS LIKE 'Threads_connected'`, `SELECT @@read_only`.
- **Timeout** (required, default 5s), **Retries** (required, default 2).

**Succeeds** when the connection establishes, the query runs without error, and results return within the timeout and within the size limit: **16 MiB** and **100,000 rows**, past which the check fails with "The database's answer is larger than ...". Count in the query (`SELECT COUNT(*)`) rather than returning rows. **Reports** connection latency, query latency, total latency, row count, column names, and an error-type classification on failure (connection / syntax / timeout). **Common issues:** connection refused (not listening/firewall), authentication failed, database missing or insufficient permissions, query timeout (slow query or load), SQL syntax error.

**Security:** keep the password as a [secret](secrets.md) and write `{{secret:name}}` in its place; create a dedicated **read-only** monitoring user with minimal (SELECT-only) permissions; connection strings and the check target/config are **encrypted at rest** (Fernet, AES-128-CBC + HMAC) and passwords are scrubbed from logs; ensure the agent can reach the database (firewall). Prefer simple queries (avoid table scans), monitor connection vs query latency separately, alert on slow queries (>1000ms), and test against a replica first.

```
Display Name: Production DB Health
Type: mysql    Target: mysql://monitor_user:pass123@db-primary.example.com:3306/production
Query: SELECT COUNT(*) FROM users WHERE active = 1
Interval: 60s  Timeout: 5s
```

### 7. PostgreSQL

Test PostgreSQL connectivity and execute a query. Same metrics, size limit, common issues, and security model as MySQL.

**Fields:**

- **Target / Connection String** (required): `postgres://username:password@hostname:port/database` (or `postgresql://`; port defaults to 5432; PostgreSQL uses SSL if available). Write `@` in a password as `%40` and a space as `%20`. A URL a driver could read two ways is refused when saved and each time the check runs: one with no `//`, whitespace or a control character, a `service` parameter, or a host that is not a plain name or a bracketed IPv6 address.
- **Query** (optional, default `SELECT 1`), **Timeout** (required, default 5s), **Retries** (required, default 2).

Useful PostgreSQL monitoring queries:

```sql
SELECT pg_is_in_recovery();                          -- is this a replica?
SELECT count(*) FROM pg_stat_activity;               -- active connections
SELECT pg_database_size('production');               -- database size
SELECT EXTRACT(EPOCH FROM (now() - pg_last_xact_replay_timestamp()));  -- replica lag (sec)
SELECT count(*) FROM pg_stat_activity                -- long-running queries
  WHERE state = 'active' AND query_start < now() - interval '1 minute';
```

```
Display Name: PostgreSQL Primary Health
Type: postgres   Target: postgres://monitor_user:pass123@pg-primary.example.com:5432/production
Query: SELECT pg_is_in_recovery()
Interval: 60s    Timeout: 5s
```

### 8. Synthetic (Playwright)

Execute Playwright scripts for browser-based monitoring and user-journey testing. **Use for:** login flows, e-commerce checkout, form submissions, multi-step workflows, JavaScript-heavy apps, visual regression (via screenshots).

> ⚠️ **Admin only — arbitrary code execution.** Synthetic checks run user-provided Python via `exec()` with Playwright. Only admins can create/modify them. Scripts are **AST-validated** (blocking obvious attacks — `eval`, `exec`, `os`, `subprocess`, etc.); every operation is logged with a `SECURITY AUDIT` prefix; a prominent warning banner shows when creating/editing. AST validation is a guardrail, **not** a sandbox (it's bypassable) — treat the ability to create a synthetic check as equivalent to host access, and use only in trusted, self-hosted, single-organization deployments. **Not multi-tenant safe** (currently requires additional sandboxing for managed SaaS). See [SECURITY.md](../../SECURITY.md).

**Fields:**

- **Target** (required): the URL to start the browser session.
- **Shared Script**: one kept in **Settings → Scripts** that several checks run, in place of a script of the check's own. See [Sharing one script](../guides/synthetic-checks-guide.md#sharing-one-script).
- **Parameters**: a JSON object the script reads as `params`, for what differs from one check to the next.
- **Secrets**: the [secrets](secrets.md) the script is given, read as `params.secrets["name"]`.
- **Script Code** (required without a shared script): Python that defines `async def run_check(page)`, or `run_check(page, target, params)` to be given the check's target and parameters too; `page` is a Playwright page. It must return a dict with at least `status`. May include `steps`, `errors`, and any custom fields.
- **Timeout** (required, default 30s): script execution timeout, separate from Playwright's own timeouts.
- **Retries** (required, default 2).

**Return dict fields:** `status` (required — `"success"` or `"failure"`; a run without one, or with any other, fails); `steps` (optional list of strings); `errors` (optional list, which fails nothing by itself); any custom fields (stored in result metadata).

**Script structure** — the script defines `async def run_check(page)`, given a Playwright Page, which returns the dict; a script without it is refused when saved:

```python
async def run_check(page):
    # Navigate to the page
    await page.goto("https://example.com")

    # Wait for an element, then interact
    await page.wait_for_selector("#login-button")
    await page.click("#login-button")
    await page.fill("#username", "testuser")
    await page.fill("#password", "testpass")
    await page.click("button[type='submit']")

    # Wait for navigation
    await page.wait_for_url("**/dashboard")

    # Return the result
    return {
        "status": "success",  # or "failure"
        "steps": [
            "Navigated to login page",
            "Filled credentials",
            "Logged in successfully",
        ],
        "custom_metric": 1234,
    }
```

**Succeeds** when the script runs without exception, returns `status == "success"`, and finishes within the timeout. **Reports** script execution time, captured browser console errors and failed HTTP requests, the returned steps, a final-state **screenshot** (PNG) and a Playwright **trace** (both stored in the DB and viewable in the check detail panel by an editor or an admin — the trace opens in the Playwright Trace Viewer; a viewer is not shown them, since they record the pages the script drove, login forms included, and cannot be masked), and any custom fields. **Common issues:** timeout, element/selector not found, script syntax/runtime error, browser crash (OOM).

**Runs:** the check's panel shows the newest run: its outcome, steps, timings, screenshot and trace. **Run** above them lists the newest 50 in the panel's range, and up to 50 failed ones older than those, each with its outcome, time and duration; choose one to see its own. Every failed run keeps its screenshot and trace, and of the runs that passed only the newest does ([which runs keep them](../guides/synthetic-checks-guide.md#which-runs-keep-their-artifacts)). They are for editors and admins, who can also open them over the [admin API](admin-api.md) and [MCP](mcp.md).

**Example — verify a login flow:**

```
Display Name: User Login Flow
Type: synthetic   Target: https://app.example.com/login
Timeout: 30s
Script Code:
  await page.goto("https://app.example.com/login")
  await page.fill("#email", "test@example.com")
  await page.fill("#password", "testpass123")
  await page.click("button[type='submit']")
  await page.wait_for_url("**/dashboard")

  # Confirm the dashboard rendered the user's name
  user_name = await page.text_content(".user-name")

  return {
      "status": "success" if user_name else "failure",
      "steps": ["Logged in", "Verified dashboard"],
      "user_name": user_name,
  }
```

**Security best practices:** review all script code before saving; use dedicated **test** accounts (never production credentials); monitor executions in the audit logs; set resource limits and consider a separate agent for synthetic checks (isolation). **Performance:** synthetic checks are resource-intensive (CPU, memory) — keep concurrency low (agent default 5), use longer intervals (300s+), and watch agent subprocess and file-descriptor counts.

______________________________________________________________________

## Try a check before you save it

**Test** in the check form runs what the form holds, once, on its agent, and shows the result in the form. Nothing is saved, no result is stored and nobody is notified, so you can put a wrong assertion right before the check exists. The check panel's **Run now** (▶) does the same for a saved check, without waiting for its interval.

|                      | Test     | Run now, check enabled                             | Run now, check disabled |
| -------------------- | -------- | -------------------------------------------------- | ----------------------- |
| Result stored        | no       | yes, as any of its runs                            | no                      |
| Alerts               | none     | as for any of its runs                             | none                    |
| Retries              | none     | the check's own; you see the first attempt at once | none                    |
| Screenshot and trace | not kept | as for any of its runs                             | not kept                |

With **Keep Failed Answers** on, a failed run shows the start of the answer too. That of a test, or of a disabled check, is read by whoever asked for the run, or an admin, for an hour, and is stored nowhere else.

**How long it takes.** The agent hears of the first run when it next reports or sends its heartbeat: within about 10 seconds for one whose checks report all the time, at most its heartbeat interval (60 seconds unless you changed it) for an idle one. It then asks for more for five minutes, so the next try starts within about a second.

**Which agents can.** An agent that is active, online and of this release or later; any other is refused at once, with the reason. A run does not wait behind the agent's other checks or its network scans: two at a time have places of their own, and one person holds one of them at most, so a second try on the same agent starts when the first has ended. A run that waits says when it is given up. For a check that several agents run (replicate), **Run now** asks which of them is to run it.

An editor can test and run any check but a synthetic one, which is an admin's: its script is code.

## Bulk operations

Select checks with the row checkboxes; when every check on the page is selected and there are more pages, a **Select all N checks** link appears to select every check the page's filters match (search, status, agent, type and tag), across every page. Ticking or unticking a box after that goes back to the boxes ticked on this page. Then act via the bulk bar:

- **Enable** / **Disable** — run as background maintenance jobs (not instant); agents start/stop the checks on their next sync once the job completes.
- **Modify** — opens a panel to change interval, timeout, retries and agent for all selected checks; blank fields mean no change. Queues a background bulk-modify job.
- **Delete** — the first click says what the delete does (how many checks go, how many synthetic ones stay, where the checks that depend on them move); a second one within 10 seconds of that confirms it and queues a background bulk-delete job that removes the checks and cascades through their results.

**Select all N checks** acts on those N or on nothing: when other checks match by the time you act, even as many (a status filter, or someone else's change), the action is refused and says so; reload the page, look again and select again. One action takes at most 10,000 checks; a larger selection is refused, so narrow the filters.

While a delete or an import runs, a change of which checks depend on its checks, or a delete of one of them, is refused as busy: send it again. One of more than 1,024 checks can refuse the same for a few others too. A modify that is at work holds up only an edit, a move or a delete of the checks it changes. While one of more than 128 checks in dependencies still waits for a check that another change holds, a few checks it does not change can be refused as busy in the same way.

The job's status shows above the list. When some checks failed (a synthetic check in an editor's selection, a check deleted meanwhile), it shows how many and the first errors, and stays until you reload the page.

### Bulk modify panel fields

| Field              | Range / options                                       |
| ------------------ | ----------------------------------------------------- |
| Interval (seconds) | 1–86400                                               |
| Timeout (seconds)  | 1–300                                                 |
| Retries            | 0–10                                                  |
| Agent              | Reassign to a different agent (one that takes checks) |

______________________________________________________________________

## Configuration guidelines

| Interval   | Use case                          | Resource impact |
| ---------- | --------------------------------- | --------------- |
| 10–30s     | Critical production services      | Very high       |
| 60s        | Standard monitoring (recommended) | Moderate        |
| 300s (5m)  | Non-critical or slow services     | Low             |
| 900s (15m) | Periodic batch-job checks         | Very low        |
| 3600s (1h) | Daily backup validation           | Minimal         |

**Timeouts** (rule of thumb: ⅓–½ of the interval): ping 1–2s, HTTP 3–5s, TCP 2–3s, DNS 5s, database 5–10s, synthetic 30–60s.

**When a check runs:** checks scheduled together (every check when the agent starts, a set just imported) start one after another over 5 seconds, or a tenth of the check's interval when that is shorter, so each measures its target and not the others. From then on a check keeps its own beat: it runs every interval after its first run, and a reload moves only the checks it changed.

**Retries:** 0 = fail immediately on first error (not recommended); 1 = one retry, reduces false positives; 2 = default; 3 = extra resilience for flaky services; >3 = rarely needed, lengthens detection time.

______________________________________________________________________

## Workflows

**Create a standard HTTP health check.** New Check → Type `http` → Display Name "Production API Health" → Target `https://api.example.com/health` → Method GET → Expected Status 200 → Interval 60s, Timeout 5s → Assignment Manual + production agent → attach an alert (e.g. "Critical Services Alert") → Create Check.

**Clone across environments.** Find the check → **Clone** → change Display Name ("Staging API Health") and Target (`https://staging-api.example.com/health`) → pick the staging agent → Create Check. Repeat per environment.

**Bulk-modify intervals.** Apply filters (Agent = prod, Type = http) → check Select All → click **Select all N checks** → **Modify** → Interval 300 → Apply Changes.

**Disable for maintenance.** Filter Tag = customer-facing → select all → **Disable** → do the maintenance → re-select and **Enable**.

**Reassign to a new agent.** Filter Agent = old-agent → select all → **Modify** → Agent = new-agent → Apply Changes → reload the new agent to pull immediately.

______________________________________________________________________

## Troubleshooting

| Symptom                                     | Cause / fix                                                                                                                                                                                                                                                                                                                     |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Check not executing**                     | Confirm it's enabled (green toggle) and the agent is online and approved; click **Reload** on the agent card to force a sync                                                                                                                                                                                                    |
| **No results in the dashboard**             | The check hasn't run yet (wait up to one interval); confirm the agent is sending results (reporter backlog = 0); the "Last Check" column should update                                                                                                                                                                          |
| **"Invalid configuration" on create**       | Read the field in the error — common: a scheme in a ping/tcp target, port out of 1–65535, timeout ≥ interval, invalid JSON in headers/body                                                                                                                                                                                      |
| **Result error "Invalid configuration: …"** | The agent cannot run the check as written: a TCP target with no port, a missing setting, a host name with a label over 63 characters or a null character, a port that is not a number, or a check type this agent does not run (update the agent). The check fails at its own interval, and its alerts fire, until it is edited |
| **Succeeds locally, fails on the agent**    | The agent is in a different network / DNS / firewall context — SSH to the agent host and test connectivity manually                                                                                                                                                                                                             |
| **Bulk operation didn't affect all checks** | Read the job's status above the list: it names what failed; confirm **Select all N checks** was clicked; review the active filters (they may exclude some); ensure you have permission                                                                                                                                          |

______________________________________________________________________

## Related

- [Heartbeats](heartbeats.md) — be told when a backup or a scheduled job stops running
- [Dashboard](dashboard.md) — viewing check results and status
- [Agents](agents.md) — managing the agents that execute checks
- [Alerts](alerts.md) — notifications for failed checks, and the **Depends On** dependency
- [Import/Export](import-export.md) — bulk check configuration as JSON
