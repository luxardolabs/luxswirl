# Admin API

The admin API lets scripts and tools manage LuxSwirl over HTTP, under `/api/v1/admin`. Each call carries a personal API token, and the token acts as the user who made it, narrowed by its scopes: it can do what both the user's role and its scopes allow, never more than that user can do in the web UI.

## API tokens

| Action | Where                                                      | Notes                                                                                          |
| ------ | ---------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Create | **My Account** panel → **API Tokens**                      | Give it a name (what it is for), an expiry (30 days, 90 days, 1 year or never) and its access. |
| Copy   | Shown once, right after creating it                        | Only a hash is stored. A lost token cannot be recovered; revoke it and create another.         |
| Revoke | **My Account** → **API Tokens** → **Revoke** (click twice) | Takes effect on the next request.                                                              |

You can have at most 25 live tokens, counting neither revoked nor expired ones. At the limit the form refuses another until you revoke one; if you already have more than 25, they all keep working.

The token list shows each token's name, its first characters (`lsw_` and 8 more), its access, when it was created and last used, and when it expires.

A token stops working when any of these is true:

- it is revoked, or past its expiry;
- its user changes their password, or an admin resets it (every token of that user is revoked, as their sessions end);
- its user must change their password before using LuxSwirl again;
- its user is deactivated (every token of that user is revoked, as their sessions end, so reactivating the user brings none back), or deleted (the token is deleted with them).

A login lockout (too many wrong passwords) does not stop a token: the lockout guards the password, and anyone who knows a username can trigger one.

A token carries its user's role at the time of each request, so changing a user's role changes what their tokens may do.

### Scopes

A token's scopes narrow its user's role; they never widen it. A scope is `family:action`, with the same vocabulary as the fleet's other services:

| Part   | Values                                                                                                                                                                                                |
| ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| family | `checks` (with their results, export and import), `agents`, `alerts`, `notifications`, `jobs` (agent jobs and background jobs), `status_pages`, `registration_keys`, `settings`, `scheduler`, `users` |
| action | `read`, `write`, `admin`                                                                                                                                                                              |

`checks:*` grants every action on checks, `*:read` reading everything, and `*` everything. A read (`GET`) needs `family:read`; any other call needs `family:write`, or `family:admin` for the families only an admin works with (`registration_keys`, `settings`, `scheduler`, `users`, and check export and import). A call the scopes do not grant gets `403` naming the scope it needs, even when the user's role would allow it.

A synthetic check runs its script on an agent, so everything only an admin may do to one needs an admin's token that also grants `checks:admin` (`checks:*`, or `*`): creating, changing, cloning, enabling, disabling or deleting one, naming one in a bulk selection or a dependents list, attaching an alert to it or detaching one, and moving or deleting one with its agent. A token without it, an admin's **Read and write** among them, is refused those calls as an editor's is (`403`), and nothing is changed.

A call that reaches another family's data needs that family's scope as well:

| Call                                                                  | Also needs                     | Why                                                                                    |
| --------------------------------------------------------------------- | ------------------------------ | -------------------------------------------------------------------------------------- |
| `POST /api/v1/admin/jobs/{id}/checks`                                 | `checks:write`                 | It creates checks                                                                      |
| `POST /api/v1/admin/checks/bulk/create` with `alert_ids`              | `alerts:write`                 | It assigns the alerts                                                                  |
| `POST /api/v1/admin/checks/bulk/modify` with `alert_id`               | `alerts:write`                 | It assigns the alert                                                                   |
| `POST /api/v1/admin/notification-providers/{id}/test` with `check_id` | `checks:read`                  | It sends the check's latest result                                                     |
| `POST /api/v1/admin/checks/{id}/clone` of one with alerts             | `alerts:write`                 | The copy is assigned the check's alerts; one with none to copy needs no more           |
| `DELETE /api/v1/admin/agents/{id}`                                    | `checks:write`                 | The agent's checks are deleted with it                                                 |
| `POST /api/v1/admin/agents/{id}/key`, `.../key/regenerate`            | `agents:admin`, `checks:admin` | An agent key reads the agent's checks, credentials included, and reports their results |

The **Access** choice when creating a token sets its scopes:

| Access         | Scopes              | Can                                                                                         |
| -------------- | ------------------- | ------------------------------------------------------------------------------------------- |
| Read only      | `*:read`            | Read everything the user can see; change nothing. The default.                              |
| Read and write | `*:read`, `*:write` | Also make the changes an editor can, short of the admin-only families and synthetic checks. |
| Full           | `*`                 | Everything the user's role allows.                                                          |

Tokens made before scopes existed hold `*`.

## Calling the API

Send the token as a bearer token:

```bash
curl -H "Authorization: Bearer lsw_..." https://luxswirl.example.com/api/v1/admin/me
```

```json
{
  "data": {
    "user_id": "3f6c…",
    "username": "alice",
    "role": "editor",
    "token_id": "9b21…",
    "token_name": "ci",
    "token_expires_at": "2027-01-24T10:00:00Z",
    "token_scopes": ["*:read"]
  }
}
```

Every success body is that envelope: the answer is under `data`, whatever the route returns (an object, a page, a job). A `204` has no body. Every error, at every status, is one shape:

```json
{"error": "VALIDATION_ERROR", "message": "Request validation failed", "errors": [{"loc": "body.interval_seconds", "type": "greater_than_equal"}], "request_id": null}
```

`error` is a stable code (`VALIDATION_ERROR`, `NOT_FOUND`, `UNAUTHORIZED`, `TOO_MANY_REQUESTS`, `INTERNAL_ERROR`, …), `message` is for a person, and `errors` names each refused field by its path and kind, never the value sent. An error the service raises for a reason of its own (a check that is busy, a name already taken) may add a `detail` beside them. The API's OpenAPI document publishes both shapes; the repository commits it as `apps/backend/openapi.json`.

| Method | Path                         | Role | Returns                                                     |
| ------ | ---------------------------- | ---- | ----------------------------------------------------------- |
| `GET`  | `/api/v1/admin/me`           | any  | The token's user, their role, and the token with its scopes |
| `GET`  | `/api/v1/admin/openapi.json` | any  | The admin API's OpenAPI document                            |

A missing, unknown, revoked or expired token gets `401` with `WWW-Authenticate: Bearer`. The message says whether no token was sent or the one sent is not accepted; an unknown, a revoked and an expired token read alike. A token that is revoked, or whose user is disabled or given another role, while its request runs gets the `401` too, and the request changes nothing. A registration key (`luxswirl_rk_`) sent as a token is named as one from its prefix alone, whether or not such a key exists. A valid token whose user lacks the role a route needs, or whose scopes do not grant the call, gets `403`. A browser session cookie does not authenticate the admin API.

## Checks

A check is addressed by its own id. Reads take any token; writes take an editor's or an admin's. Any write to a synthetic check (create, change, clone, enable, disable, delete) is an admin's alone, with a token that grants `checks:admin` ([Scopes](#scopes)), and only a synthetic check keeps a `script_code`.

| Method   | Path                                | Role   | Does                                                                                                          |
| -------- | ----------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/checks`              | any    | One page of checks (see below)                                                                                |
| `GET`    | `/api/v1/admin/checks/count`        | any    | How many checks the list's filters match, and the tags those carry with a count each                          |
| `GET`    | `/api/v1/admin/checks/{id}`         | any    | One check                                                                                                     |
| `POST`   | `/api/v1/admin/checks`              | editor | Create a check: the check's fields plus `agent_id`; `201`                                                     |
| `PATCH`  | `/api/v1/admin/checks/{id}`         | editor | Change the fields sent; `add_tags` and `remove_tags` change only the tags they name, `tags` replaces them all |
| `DELETE` | `/api/v1/admin/checks/{id}`         | editor | Delete it; `204`, or `409` (`CHECK_BUSY`) while something holds it or its results: send it again              |
| `POST`   | `/api/v1/admin/checks/{id}/clone`   | editor | Copy it; the body (optional) holds fields to change and a target `agent_id`; `201`                            |
| `POST`   | `/api/v1/admin/checks/{id}/enable`  | editor | Enable it                                                                                                     |
| `POST`   | `/api/v1/admin/checks/{id}/disable` | editor | Disable it                                                                                                    |

The list takes `page` (from 1) and `per_page` (1-200, default 50), and filters `agent_id`, `check_type`, `tag`, `search` (name, or the target as the token is shown it: an editor's with its credentials masked, a viewer's by its scheme, host and port), `enabled_only` and `status` (`up`, `down` or `unknown`). A `tag` or `search` holding a control character (a NUL, an escape, a line break, a bidi override) is a `422` here and on every admin list's `search`; a zero-width joiner, a ZWNJ or a soft hyphen, which a stored name can hold, is searched for as written. An empty or blank `tag` or `search` is no filter, as a form's blank field means.

Every check the API returns carries its health, as the status dashboard shows it:

- `latest_status` is `down` while any agent that runs the check now has a failing latest result within its silence threshold, `up` when every one succeeds, and `unknown` when none has a result (it never reported, or has gone silent).
- `degraded` is true while a check that is `up` is slower than its own `latency_warn_ms`, by `slowest_latency_ms`: the slowest of the latest results of the agents that run it now. `latest_status` stays `up`.
- `latest_latency_ms` is that result's latency, null when it is `unknown`.
- `success_rate_24h` is the percentage of the last 24 hours' results that succeeded, null with none.

The list answers with the page every admin-API list uses, under `data`:

```json
{"data": {"items": [...], "total": 120, "page": 1, "per_page": 50, "total_pages": 3, "has_next": true}}
```

Walk the pages with `page` until `has_next` is false.

A create or change refuses what the web UI refuses, with the same message: an address the network protection blocks, an unknown agent (`404`), an agent awaiting approval, rejected or archived, a synthetic script the security validation refuses, a field the API does not take, a required field set to `null`, or an invalid value (`422`). A name another check of the agent has is a `409` with `CHECK_NAME_TAKEN`, for a create, a clone (a clone onto its source's agent needs a `display_name` of its own) and a rename; a bulk move refuses each check whose name the target agent has, and moves the rest. A check is also refused (`409`, `CHECK_NAME_TAKEN`) when it would run on an agent beside another check of its name, type and target host, either of the two placed by selector (replicate or distribute): the two would write one metrics series. That is judged when a check is made, edited or moved, not when an agent joins a selector's pool later. A clone keeps its source's dependency unless the body sets `depends_on_check_id`, and its source's alerts, each turned on or off and with the overrides it has on the source, but never snoozed.

In a change, and in what a clone changes, a setting left out is kept and an optional one sent as `null` is cleared: `{"port": null}` puts a DNS check back on port 53. A DNS check that names no `record_type` asks for `A` records.

`interval_seconds` left out, or `null`, gives the check no interval of its own: it runs every 60 seconds, and reads `null`. A create that leaves `retry_attempts` out, or sends it as `null`, takes the setting `check.default_retry_attempts` (2 unless changed); send `0` for a check that never retries. A change that clears it gives none.

A TCP check's `target` is stored as `host:port` (an IPv6 address as `[addr]:port`). A `port` sent with a target that has none is stored in it, and a `port` changed alone takes the place of the one the stored target holds. A TCP check with no port, or a request whose `target` and `port` name different ones, is a `422`. A DNS check's `nameserver` is an IP address (a name or a URL, DNS over HTTPS among them, is a `422`), and its `port` is the nameserver's; on any other type `port` is a `422`, since its port belongs in the URL or the connection string.

A `replicate` or `distribute` check names the agents it runs on in `agent_selector`: `{"tags": [...]}` for the agents with every tag (with `"match_mode": "any"`, in any case, with one of them), or `{"agent_ids": [...]}` for the agents of those names. One that names none, or names them by anything but a list of strings, is a `422`.

An http or json check passes on one `expected_status`, or on every status in `accepted_statuses`: a list of codes and classes (`["200", "401", "2xx"]`, at most 20). Send one of the two: both at once is a `422`, setting one takes the other's place, and `null` clears it. A list is refused with a `422` naming the agents to update while an agent that would run the check is too old to judge it.

`headers` (an object of names and values), `body` and `connect_to` (`"10.0.0.5:443"`) say what an http or json check sends and where it connects; see [Checks](checks.md#headers-body-and-address). A change of `headers` replaces them all, and `{}` or `null` clears them. A viewer's token reads each header's value, and the body, as `***`.

An http check's `assertions` say what its page must hold, at most 20 of `{"on": "title" | "body", "op": "contains" | "not_contains" | "matches", "value": "..."}` ([Page assertions](checks.md#page-assertions)). A json check's are each `{"query": "<JSONata>", "op", "value"}`, `op` one of `eq`, `ne`, `exists`, `not_empty`, `gt`, `lt`, `between`, `contains`, `matches`, `age_lt` ([JSON assertions](checks.md#json-assertions)); a number, `true` or `false` may be sent as itself and is kept, and read back, as text, and `exists` and `not_empty` take no `value`. A change replaces the whole list, `null` clears it, and a change of `check_type` clears it unless it sends another. A list no agent could judge (an unknown `on` or `op`, a blank `value`, a regular expression that does not parse, a check that is neither http nor json or that asks by `HEAD`) is a `422`, as is one an agent that would run the check is too old for. One bulk create or import takes at most 50,000 assertions over all its checks, whose regular expressions hold at most 500,000 characters together; one with more is a `422` (`too_many_assertions`), and nothing is queued: send its checks in several.

`keep_failed_answer` keeps the first 4 KB of the answer each time an http or json check fails, off unless set ([what that stores, and who reads it](checks.md#2-http--https)).

`tls` has a tcp check finish a TLS handshake once connected and report the certificate, unverified, so an expiry alert covers it; off unless set ([watching a certificate that is not on a website](checks.md#3-tcp)). It is a `422` while an agent that would run the check is too old for it.

A viewer's token reads `target`, `connection_string` and a DNS check's `nameserver` as where they point and nothing more: the scheme, host and port (`https://user:pw@api.example.com:8443/v1?token=x` reads `https://api.example.com:8443`, `host=db port=5432 password=x` reads `host=db port=5432`), and `***` for a host that cannot be read with certainty. A database check's `query`, the `description` and the text of `assertions` are free text, so they are read with their credentials masked: a credential LuxSwirl issued (an API token, a registration, agent or metrics key, a recovery secret) and the user and password of any URL read `***`, as does the value of any key that names a secret (`password`, `client_secret`, `x-api-key`, `AccountKey`, `sig`, and others) and a webhook's path; that mask works from a list of the forms a credential takes, so a form not on it stays visible. A synthetic check's `script_code` is left out. Every other field (`display_name`, `tags`, `expected_value`, `expect_value`, `json_path`) reads as written, so keep credentials out of them. An editor's or an admin's token reads them as stored.

### Try a check, or run one now

| Method | Path                                 | Role   | Does                                                                                              |
| ------ | ------------------------------------ | ------ | ------------------------------------------------------------------------------------------------- |
| `POST` | `/api/v1/admin/checks/test`          | editor | Run a check once on its `agent_id` without saving it: the body a create takes; `202` with the run |
| `POST` | `/api/v1/admin/checks/{id}/run`      | editor | Run a saved check now, enabled or not; `{"agent_id": …}` only when several agents run it; `202`   |
| `GET`  | `/api/v1/admin/checks/runs/{run_id}` | editor | A run you asked for (any, for an admin); `?wait=` up to 50 seconds for its end                    |

A run is `waiting` for its agent, `running`, `finished` with a `result` (whether the check passed or failed), or `failed` with an `error` that says why there is none. What each stores, how long the agent takes and which agents can: [Try a check before you save it](checks.md#try-a-check-before-you-save-it).

A synthetic check is an admin's to run either way, with a token that grants `checks:admin`. Addresses and scripts are judged as at a save. One user asks for at most 30 runs a minute, over the web, this API and MCP together, has at most 5 open on one agent, and an agent has at most 20; past any of them, `429`. At most 4 of a user's requests are held open by `wait` at once: one more is answered as the run is. A run and its result are deleted an hour after it ends.

### Bulk actions

Each takes `{"check_ids": [...]}`, 1 to 10,000 ids; a modify adds the fields to change. In place of ids, `filters` names every check the list would show for them (`agent_id`, `check_type`, `enabled_only`, `tag`, `search`, `status`), and `expected_count`, which it needs, how many that is:

```json
{"filters": {"tag": "lab", "status": "down"}, "expected_count": 12}
```

When another number matches, nothing is done and the `422` says how many do. A delete takes no `status` filter: a check's health changes by itself, so as many could match and not be the ones you saw.

| Method | Path                                | Role   | Does                                                                                                                                                                                              |
| ------ | ----------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST` | `/api/v1/admin/checks/bulk/enable`  | editor | Enable them now; returns `{"success_count", "failure_count", "errors"}`                                                                                                                           |
| `POST` | `/api/v1/admin/checks/bulk/disable` | editor | Disable them now; same answer                                                                                                                                                                     |
| `POST` | `/api/v1/admin/checks/bulk/delete`  | editor | Delete them and their results in the background; `202` with the job                                                                                                                               |
| `POST` | `/api/v1/admin/checks/bulk/modify`  | editor | Set `interval_seconds`, `timeout_seconds`, `retry_attempts`, change tags (`add_tags`, `remove_tags`, or `tags` to replace them all), move to `agent_id`, or assign `alert_id`; `202` with the job |

The whole selection is judged before anything runs: an id no check has refuses it (`422`), and so does a synthetic check in the selection of anyone but an admin whose token grants `checks:admin` (`403`). Nothing is changed or queued. A modify must set at least one field, and none to `null`. An unknown `agent_id` or `alert_id` is a `404`, and moving checks to an agent awaiting approval, rejected or archived is a `422`.

#### Trying one first

`"dry_run": true` in the body of any of the four, of a bulk create or of an [import](#export-and-import) says what the call would do, and changes and queues nothing. It answers `200` at once:

```json
{
  "dry_run": true,
  "success_count": 2,
  "failure_count": 1,
  "errors": ["This agent already has a check named db"],
  "skipped_count": 0,
  "moved_up_count": 0,
  "checks": [
    {"check_id": "…", "name": "db", "outcome": "refuse", "reason": "This agent already has a check named db"},
    {"check_id": "…", "name": "web", "outcome": "update", "reason": null}
  ],
  "not_listed_count": 0
}
```

- `outcome` is `create`, `update`, `enable`, `disable`, `delete`, `skip` (an import in `merge` whose name the agent has) or `refuse`; the refused ones come first. A `reason` beside `create` or `update` says that the check would be made or changed without the parent it names. `moved_up_count` is how many checks a delete would move up to another parent.
- It is the real call, done and undone: the same judgement, the same locks while it runs, the same errors. What refuses the whole call (an unknown id, another number than `expected_count`, a synthetic check the token may not touch) refuses its dry run with the same status.
- It is judged in the request, so a modify, a create or an import takes at most 1,000 checks with `dry_run`; more is a `422`. It answers `409` when another write holds what it needs, or waits for what it holds itself (a pause of the agent, say): send it again. One that takes over 45 seconds, or whose hosts' names take over 15 to look up, is ended with a `422`: send it in parts.
- It tells what would happen now. A check changed before the real call is judged as it is then.

### Bulk create

| Method | Path                               | Role   | Does                                                                 |
| ------ | ---------------------------------- | ------ | -------------------------------------------------------------------- |
| `POST` | `/api/v1/admin/checks/bulk/create` | editor | One check per URL on an agent, in the background; `202` with the job |

A name that one of the agent's checks already has takes a number (`web (2)`), a given name too, and a name left out is read from the target as a viewer reads it. A job's errors name each URL by its entry number.

It takes `{"agent_id", "items": [...], "alert_ids"?}`: 1 to 10,000 items, each `{"url", "display_name"?, "interval_seconds"?, "timeout_seconds"?, "retry_attempts"?, "retry_interval_seconds"?, "expected_status"?, "accepted_statuses"?, "assertions"?, "keep_failed_answer"?, "http_method"?, "verify_ssl"?, "enabled"?, "tags"?, "resend_notification_after"?}`. The type of each check comes from its URL's scheme: `http://` and `https://` make an HTTP check, a URL with no scheme is taken as `https://` (`example.com/health`, `example.com:8443/health`), and another scheme names the check type (`tcp://host:port`, `ping://host`, `dns://example.com` for its `A` records, or a `mysql://` or `postgres://` connection string); a URL that names a synthetic or json check is that item's failure. An item field not listed is a `422`. Every check made is given each alert in `alert_ids`; an alert deleted before the job runs is reported in its `errors` instead. An unknown agent is a `404`; an agent that is not approved, or an alert that does not exist, is a `422`, and nothing is queued. Each URL is made on its own, so one the database refuses leaves the rest.

### Export and import

An agent's checks, out and back in. Both take an admin's token, as the web UI's import/export panel does: an export carries every check's target, credentials included.

| Method | Path                                      | Does                                                                   |
| ------ | ----------------------------------------- | ---------------------------------------------------------------------- |
| `GET`  | `/api/v1/admin/agents/{id}/checks/export` | The agent's checks: the same document as the web download              |
| `POST` | `/api/v1/admin/agents/{id}/checks/import` | `{"mode"?, "checks": [...]}`, in the export's form; `202` with the job |

An import takes 1 to 10,000 checks. `mode` is `merge` (the default: a check whose name the agent already has is skipped) or `replace` (it is overwritten). Every entry is held to the export's form when the request arrives: one that is not (an unknown field, or a value outside what a check takes) is a `422` naming it, and nothing is queued. When the job runs, each entry is made on its own, so one the database refuses is that entry's error, never the rest's. In the job's `progress`, `created`, `updated`, `skipped` and `failure_count` (with `errors`) count each entry once: a failed one made or changed no check. A check that was made or changed and whose parent could not be linked is counted apart, in `parent_not_linked_count`, and named with the reason in `parent_not_linked` (the first 50). A name met twice in one import is skipped or overwritten like a name the agent had. An unknown agent is a `404`, and one that is not approved a `422`: it keeps the checks it has. An export carries each check's whole configuration, every type's own settings and its dependency included (the fields are in [Import / Export](import-export.md#check-fields)), so an import recreates the checks, linked whatever the order of its entries; under `replace`, a setting an entry leaves out keeps the check's value, and one it names as `null` is cleared.

### Background jobs

| Method | Path                                         | Role   | Returns                                           |
| ------ | -------------------------------------------- | ------ | ------------------------------------------------- |
| `GET`  | `/api/v1/admin/maintenance-jobs/{id}`        | any    | The job's `status`, `progress` and owner          |
| `POST` | `/api/v1/admin/maintenance-jobs/{id}/cancel` | editor | The job, `failed` as cancelled; only while queued |

`status` goes `queued` → `running` → `done` or `failed`. A cancelled job goes straight from `queued` to `failed`, with the `error` `Cancelled before it ran`. A job is cancelled only while it is queued, by its owner (`owner_id`, while still an active editor or admin) or by an admin whose token grants `checks:admin`; another editor, and an admin's **Read and write** token, get `403` for a job that is not theirs. A running job commits its changes as it goes, so it is never stopped half way: a running or finished job gets `409` with `JOB_STARTED`. A cancel sent again for a job already cancelled answers the cancelled job again, so a retried request is safe. A cancel and the worker picking the job up never both happen: whichever comes first wins. A delete of an agent or status page is one job at a time per target: sent again by the same user while theirs is queued or running, it is that job; sent by another user, it is a `409` with `JOB_QUEUED` naming the job in `detail.job_id`, until that job ends. A target whose jobs keep ending as a delete is queued answers `409` with `TARGET_BUSY`: send it again. The web UI offers the same Cancel on a queued job's status, and MCP as `cancel_maintenance_job`. Once a bulk job has run, done or failed, `progress` holds `success_count`, `failure_count` and the first 50 `errors`, so a check deleted before the job ran shows as a failure rather than disappearing. A job that changed no check is `failed`. One whose outcome could not be recorded, because the server stopped or lost its database as it ended, is `failed` too, and its `error` says it may have finished. An import's `progress` holds `total` (its entries), `created`, `updated`, `skipped`, `failure_count` and the first 50 `errors`. An import or bulk create sent again unchanged while the first is queued or running is the same job.

A job runs after the request that queued it, so its owner is judged again when it runs: if they no longer hold the role the request needed (an active editor or admin; an active admin for an import), the job fails and changes nothing. An import onto an agent deleted since fails the same way. A bulk delete or modify acts on a synthetic check only when the request that queued it could (an admin whose token grants `checks:admin`) and its owner is still an active admin when it runs: a check made synthetic after the job was queued is otherwise left as it is and reported in its `errors`. A failed job's `error`, and every error in `progress`, is a summary, never the database statement or a credential; the full error is in the server log.

### Dependents

A check can depend on one parent, which can depend on one of its own, up to 8 checks in a chain; while any check above it is failing, the dependent's alerts are suppressed (see [Alerts → Dependency suppression](alerts.md#dependency-suppression)).

| Method | Path                                   | Role   | Does                                                                             |
| ------ | -------------------------------------- | ------ | -------------------------------------------------------------------------------- |
| `GET`  | `/api/v1/admin/checks/{id}/dependents` | any    | The checks that depend on this one itself (masked for a viewer, as above)        |
| `PUT`  | `/api/v1/admin/checks/{id}/dependents` | editor | `{"dependent_ids": [...]}` becomes the whole set; returns `{"added", "removed"}` |

Heartbeats that depend on the check are not listed and are left as they are: each names its parent itself (`depends_on_check_id`, [below](#heartbeats)). A dependent that had another parent is moved, with the checks that depend on it. A replacement refuses a check depending on itself, a dependent the parent itself depends on, at any distance, and a chain of more than 8 checks (`422`); a create or change naming `depends_on_check_id` refuses the same. When a check is deleted (by itself, in bulk or with its agent), the checks that depend on it move up to its own parent, or to the nearest check above that stays; a bulk delete's job says how many in `moved_up_count`. While another request, or an import, is changing dependencies, a call that adds one can get `409`: send it again. Attaching or detaching a synthetic check is an admin's.

### Results, history and summary

Any token reads them.

| Method | Path                                                              | Returns                                                                                                                                                                                                                                          |
| ------ | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET`  | `/api/v1/admin/checks/{id}/results`                               | One page of the check's results, newest first, in the page envelope; `success=false` keeps the failed ones alone, `true` the passed ones                                                                                                         |
| `GET`  | `/api/v1/admin/checks/{id}/results/{result}`                      | One result whole, with its artifacts' metadata (name, type, size, not the bytes): a failed run's, and of the runs that passed the newest one's                                                                                                   |
| `GET`  | `/api/v1/admin/checks/{id}/results/{result}/artifacts/{artifact}` | A screenshot (`image/png`) or Playwright trace (`application/zip`) of that result: the file itself, not the envelope. An editor's or admin's, and read only through the result's own check; each artifact of a result names it in `content_path` |
| `GET`  | `/api/v1/admin/checks/{id}/history`                               | `points`: the results over the last `hours` (default 24) in time buckets of `bucket_seconds`, at most 500, or `max_points` (2-500): the buckets widen to fit                                                                                     |
| `GET`  | `/api/v1/admin/checks/{id}/summary`                               | `total`, `successful`, `uptime_percent` and latency over the last `hours`, and the `latest` result. Both take `since` (ISO 8601, at most 30 days ago) in place of `hours`                                                                        |

The results page reads the last 24 hours unless `since` and `until` (ISO 8601; a time with no zone is UTC) say otherwise; with no `until` it also holds results a fast agent clock stamped up to 5 minutes ahead. The window must run forward, span at most 31 days and start in 1970 or later (`422`). It takes `page` and `per_page` (1-200, default 50). `hours` runs from 1 to 720. A result is read through its own check: one of another check is a `404`.

Each result carries `success`, `latency_ms`, `error`, `error_type`, `error_kind`, `http_status_code`, `http_response_time_ms` and the check type's own `metrics` (DNS records, row counts, response headers, ...). **Read `error_kind`** to know what went wrong: it is what kind of failure the agent named it (`connection_refused`, `http_status`, `dns_nxdomain`, ...; the set grows, so read a value you do not know as a failure of no known kind), and it is null when the agent named none (a browser check's script failed, or the agent is an older one). `error_type` is one of six broad categories (`timeout_error`, `connection_error`, `database_error`, `query_error`, `authentication_error`, `unknown_error`), kept for older releases. The two can seem to disagree: an assertion that does not hold is `content_mismatch` and `unknown_error`, and an answer over the check's latency limit is `latency_limit` and `timeout_error`. A viewer's token reads the `error` of a result with an `error_kind` as that kind's label (`Connection refused`, `Unexpected HTTP status`), never the text the target sent; a result with none (from an agent older than its server) is read with its credentials masked, as above, and the check's own target and a DNS check's nameserver, wherever its error quotes them as configured, as their scheme, host and port, and every other URL in it cut to its host (`https://api.example.com/...`). A result read alone has `response_data`, the first 4 KB of a failed answer when the check's `keep_failed_answer` was on, or the end of what a heartbeat's job sent as it failed, else null; a viewer never reads it. Of `metrics` it reads only what the check detail panel shows (the `dns`, `mysql`, `postgres` and `synthetic` sections and `response.ssl_certificate`), every text in them masked the same way, and the DNS section's `nameserver` read as its scheme, host and port, as the check's own is: an HTTP or JSON check's response headers, cookies among them, are an editor's to read.

A synthetic check's results are read differently, since what its script reports is text about the pages it opened, and a page's URL can carry a credential in its path (a password-reset link) in forms no mask can find. A viewer's token reads its `error` as the type of what failed alone: `Synthetic check failed: Page.goto` (the Playwright call that failed), `Synthetic check failed: TimeoutError` (the exception's class, which the agent reports in the result's `synthetic.error_type`), or `Synthetic check failed`. A name is shown only from a fixed vocabulary (Python's built-in exception classes, Playwright's error classes and calls), never a word read out of the script's text. This holds for every result of a check that is or has ever been synthetic, and for any result whose metrics carry a `synthetic` section or whose error starts as the agent writes a synthetic run's failure (`Script execution failed: `, `Script execution timed out after `, ...), whatever the check's type is now: a check retyped from synthetic keeps its old runs, as does one an agent ran before it reloaded. A result whose metrics the agent cut to its size note (`metrics_truncated`), with nothing left to say what wrote its error, reads as `Check failed` or `Check failed: <type>` from the same vocabulary. The same holds in `/history`. Its `synthetic` metrics are figures alone: `status` (`success`, `failure` or `unknown`), the run's durations (`script_execution_time_ms`, `total_execution_time_ms`, `browser_load_time_ms`), the browser's `browser_timing` marks, and each step's duration and marks under `Step 1`, `Step 2`, ... in `track_durations` and `track_timings`. Errors, console errors, failed requests, step names and the script's own fields are left out. An editor's or an admin's token reads every result as stored.

## Shared scripts

One synthetic script that several checks run, each naming it as `script_ref`. An editor's token reads them. Making, changing and deleting one takes an admin's with `checks:admin`, as does pointing a check at one.

| Method   | Path                         | Purpose                                                                          |
| -------- | ---------------------------- | -------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/scripts`      | One page, by name, each with `check_count` and `agent_count`                     |
| `GET`    | `/api/v1/admin/scripts/{id}` | One                                                                              |
| `POST`   | `/api/v1/admin/scripts`      | Make one (`201`): `name`, `script_code`, `description`                           |
| `PATCH`  | `/api/v1/admin/scripts/{id}` | Change it, for every check that runs it; the answer counts the checks and agents |
| `DELETE` | `/api/v1/admin/scripts/{id}` | Delete it (`204`); one a check runs is a `409`                                   |

A synthetic check takes `script_code` or `script_ref`, never both, with `script_params` (an object) and `script_secrets` (names). A bulk modify takes `script_ref` and `script_params`, and is refused when any check of the selection is not synthetic. A viewer's token reads `script_ref` alone.

## Secrets

A [secret](secrets.md) is a credential that checks refer to as `{{secret:name}}`. An editor's token reads them, to refer to one; making and changing them takes an admin's with `secrets:admin`. No answer holds a value.

| Method   | Path                         | Purpose                                                     |
| -------- | ---------------------------- | ----------------------------------------------------------- |
| `GET`    | `/api/v1/admin/secrets`      | One page, by name                                           |
| `GET`    | `/api/v1/admin/secrets/{id}` | One, with its addresses, agents and `check_count`           |
| `POST`   | `/api/v1/admin/secrets`      | Make one (`201`)                                            |
| `PATCH`  | `/api/v1/admin/secrets/{id}` | Change the fields sent; `secret_value` gives it a new value |
| `DELETE` | `/api/v1/admin/secrets/{id}` | Delete it (`204`); one a check refers to is a `409`         |

```bash
curl -fsS -X POST https://luxswirl.example.com/api/v1/admin/secrets \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "orders-db", "secret_value": "...", "origins": ["postgresql://db.example.com"], "agent_ids": ["<agent id>"]}'
```

A check that would send a secret where it may not go is a `422`. One that refers to a secret closed to editors is a `403` for an editor, and for an admin's token without `checks:admin`.

## Heartbeats

A [heartbeat](heartbeats.md) is a check whose job calls the server. It has routes of its own, and the check routes above do not list it, make it or change it: their answers hold the types an agent runs. Its results, history, summary, alerts and status page items are read and set by its `id`, as any check's. Reading needs `checks:read`; the rest needs an editor and `checks:write`.

| Method   | Path                                            | Does                                                                                                                     |
| -------- | ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `GET`    | `/api/v1/admin/heartbeats`                      | One page, by name; filters `tag`, `search`, `status`, `enabled_only`                                                     |
| `GET`    | `/api/v1/admin/heartbeats/{id}`                 | One, with its health, `last_call_at` and `due_at`                                                                        |
| `GET`    | `/api/v1/admin/heartbeats/{id}/calls`           | The calls its job made, the newest first, without their texts; filter `kind` (`start`, `success`, `fail`, `exit`, `log`) |
| `GET`    | `/api/v1/admin/heartbeats/{id}/calls/{call_id}` | One call, with its text for an editor                                                                                    |
| `GET`    | `/api/v1/admin/heartbeats/{id}/runs`            | The runs it said it started, the newest first: start, end, `run_seconds`, `state`, `overran_at`, `unusual`               |
| `POST`   | `/api/v1/admin/heartbeats`                      | Make one (`201`)                                                                                                         |
| `PATCH`  | `/api/v1/admin/heartbeats/{id}`                 | Change the fields sent                                                                                                   |
| `POST`   | `/api/v1/admin/heartbeats/{id}/replace-address` | A new address; the old one is refused at once                                                                            |
| `DELETE` | `/api/v1/admin/heartbeats/{id}`                 | Delete it and its results (`204`)                                                                                        |
| `GET`    | `/api/v1/admin/heartbeats/{id}/export`          | Its settings as `POST` takes them, never its address                                                                     |
| `GET`    | `/api/v1/admin/heartbeats/schedule-preview`     | The next five times of a schedule that is not saved                                                                      |

```json
{"display_name": "nightly_backup", "period_seconds": 86400, "grace_seconds": 3600}
```

A job that cron or a systemd timer starts takes its `schedule` in place of `period_seconds` ([Schedules](heartbeats.md#schedules)):

```json
{
  "display_name": "nightly_backup",
  "schedule": {"type": "on_calendar", "lines": ["Mon..Fri 02:00", "Sat 04:00"], "time_zone": "Europe/London"},
  "grace_seconds": 7200
}
```

`type` is `cron`, with one line, or `on_calendar`, with at most 10; `time_zone` is `UTC` unless given. A line that cannot be read, that never comes again or that comes more than once a minute is a `422` whose `message` says why. The answer has `next_times`, the schedule's next five times with their offset, and its `period_seconds` is the longest those runs are apart. A `PATCH` with `schedule` ends the period, and one with `period_seconds` ends the schedule; both together are a `422`. The preview takes the same three as its query, `lines` once for each line:

```bash
curl -fsSG -H "Authorization: Bearer $TOKEN" https://luxswirl.example.com/api/v1/admin/heartbeats/schedule-preview \
  --data-urlencode type=cron --data-urlencode "lines=0 2 * * *" --data-urlencode time_zone=Europe/London
```

`ping_path` in the answer is where on this server the job sends its `POST`; it is a credential, and `null` for a viewer. `last_output`, also `null` for a viewer, is the end of what the job sent as it last failed, while it is down for that. Two heartbeats never share a name (`409`). `depends_on_check_id` names a check of the job's host: a call missed while it was down [tells nobody](heartbeats.md#when-the-jobs-host-is-down); `null` clears it. A check that is not there, another heartbeat, or a chain of more than 8 is a `422`.

`late` is true while its call is due and still within its grace; `latest_status` stays `up`. `max_run_seconds` limits one run (null for none), `tell_unusual_runs` makes one unlike the others a failure, and `must_contain` and `must_not_contain` are the keywords a good call's text is held to; see [Heartbeats](heartbeats.md#runs). `running_since` and `last_run_seconds` are of a job that calls `/start`. Of a call, `text`, `source_address` and `user_agent` are `null` for a viewer.

A [group](heartbeats.md#the-same-job-on-many-hosts) gives the jobs of many hosts one key, which makes a heartbeat for each name on its first call:

| Method   | Path                                              | Does                                                                                                        |
| -------- | ------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/heartbeat-groups`                  | One page, by name                                                                                           |
| `GET`    | `/api/v1/admin/heartbeat-groups/{id}`             | One, with every heartbeat its key made                                                                      |
| `POST`   | `/api/v1/admin/heartbeat-groups`                  | Make one, with its key (`201`)                                                                              |
| `PATCH`  | `/api/v1/admin/heartbeat-groups/{id}`             | Change the fields sent; `defaults` is replaced whole. The heartbeats it has stay as they are                |
| `POST`   | `/api/v1/admin/heartbeat-groups/{id}/replace-key` | A new key; the old one is refused at once                                                                   |
| `POST`   | `/api/v1/admin/heartbeat-groups/{id}/revoke-key`  | No key: its heartbeats go down as their next calls are missed                                               |
| `DELETE` | `/api/v1/admin/heartbeat-groups/{id}`             | Delete the group and its key (`204`). Its heartbeats stay, each at the address `GET /heartbeats/{id}` gives |

```json
{"name": "backups", "defaults": {"period_seconds": 86400, "tags": ["backup"]}, "max_heartbeats": 40}
```

`defaults` takes the fields of a new heartbeat, all but its name. `ping_path` is where the group's jobs send their `POST`, with `/<name>` after it; it holds the key, and is `null` for a viewer and while the key is revoked.

## Agents

An agent is addressed by its own id. Reads take any token; every change takes an editor's or an admin's, as in the web UI. A change that moves a synthetic check to another host (a rename or retag into or out of its selector, an approval it already matches) or removes one (deleting the agent that runs it) is an admin's (`403`).

| Method   | Path                                       | Role   | Does                                                                                                                                                                                                                                                                                 |
| -------- | ------------------------------------------ | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET`    | `/api/v1/admin/agents`                     | any    | One page of agents; `search` (name, hostname, address), `archived`, `exclude_pending`                                                                                                                                                                                                |
| `GET`    | `/api/v1/admin/agents/{id}`                | any    | One agent; `has_api_key` says whether it has a key, never the key or its hash                                                                                                                                                                                                        |
| `GET`    | `/api/v1/admin/agents/{id}/runs`           | any    | Its newest `limit` runs (1-200, default 50), each `running`, `stopped`, `silent` or `unknown`, with its average uptime and the share of clean stops over the 200 kept ([Runs](agents.md#runs))                                                                                       |
| `GET`    | `/api/v1/admin/agents/install`             | any    | The `compose.yml` that starts an agent of this release on another machine, with the steps; `server_url` (the address this call was made to, unless given) and `agent_name` fill it in. It never holds a registration key                                                             |
| `PATCH`  | `/api/v1/admin/agents/{id}`                | editor | Change its name, tags, configuration and the check it depends on (`depends_on_check_id`): the web edit form's fields                                                                                                                                                                 |
| `DELETE` | `/api/v1/admin/agents/{id}`                | editor | Delete it, its checks and their results in the background; `202` with the job. A replicate or distribute check it owns stops on the other agents that run it too                                                                                                                     |
| `POST`   | `/api/v1/admin/agents/{id}/{action}`       | editor | `approve`, `reject`, `pause`, `resume`, `disable`, `enable`, `archive`, `restore`, `force-reload`                                                                                                                                                                                    |
| `POST`   | `/api/v1/admin/agents/{id}/key`            | editor | A first key for an approved agent with none (a pending or rejected one is a `422`); `201` with `api_key`, shown this once (an agent fetches a key only while active and holding a recovery secret, so after a revoke its install cannot: it registers again)                         |
| `POST`   | `/api/v1/admin/agents/{id}/key/regenerate` | editor | A new key in place of the current one, which stops working; `201`, shown once. The recovery secret is kept, so an active agent recovers a key of its own, which replaces it; one that is not active, or whose secret a revoke voided, cannot. A pending or rejected agent is a `422` |
| `DELETE` | `/api/v1/admin/agents/{id}/key`            | editor | Revoke the key and void the recovery secret: that install can never recover a key, and registers again as a new pending agent for an admin to approve (one registered before recovery secrets existed needs its credentials file deleted and a restart); `204`                       |

The agent reports its own `agent_run_id` and `version`, and its `ip_address` is the one its requests come from, unless its configuration names one: a change to them, or to any field the edit form does not have, is a `422`, and a name another agent already has is a `409`. `reject`, `pause` and `disable` take an optional `{"reason": "..."}`, kept as `status_reason`. An action the agent's status does not allow (approving an active agent, resuming one that is not paused) is a `422`. `approve` returns no key: the agent fetches its own with its recovery secret, as after a web approval. Approving an agent whose recovery secret a revoke voided is a `422`: its install registers again as a new agent, the one to approve. `key` on an agent that has one is a `400`; use `key/regenerate`.

A delete is refused when queued and judged again when it runs: if its owner is no longer an active editor or admin by then, the job fails and nothing is deleted. It deletes an agent that owns a synthetic check only when the request that queued it could (an admin whose token grants `checks:admin`) and its owner is still an active admin: a synthetic check added to the agent after a delete queued by any other token fails the job, and nothing is deleted. A second delete of the same agent while one is queued or running is that job when its token has the same rights over synthetic checks, and a `409` when it does not. Poll it at `/api/v1/admin/maintenance-jobs/{id}`.

## Registration keys

The keys agents register with. Every route takes an admin's token, as the web UI's Registration Keys page does.

| Method | Path                                          | Does                                                                          |
| ------ | --------------------------------------------- | ----------------------------------------------------------------------------- |
| `GET`  | `/api/v1/admin/registration-keys`             | One page of keys, newest first; revoked ones only with `include_revoked=true` |
| `GET`  | `/api/v1/admin/registration-keys/{id}`        | One key: name, notes, usage, `status`; never the key or its hash              |
| `POST` | `/api/v1/admin/registration-keys`             | `{"name", "description"?}`; `201` with the plaintext `key`, shown only now    |
| `POST` | `/api/v1/admin/registration-keys/{id}/revoke` | `{"reason"?}`: no agent registers or recovers its key with it again           |

The token's user is recorded as `created_by` and `revoked_by`. A key revoked once stays revoked as first recorded: revoking it again is a `422`. A revoked key is kept, not deleted, so its usage and revocation stay on record. An approved agent keeps working after the key it registered with is revoked, since it uses its own key. A pending agent, or one that has not fetched its own key yet, needs the registration key for key recovery, so it needs another registration key; so does an approved agent whose own key is regenerated, since it recovers the new key the same way, and one whose key is revoked, since it registers again.

## Agent jobs

The jobs the web UI's Jobs page runs on an agent: `network_scan` (sweep a subnet for hosts and open ports) and `network_discover` (report the agent's networks to scan). A job is addressed by its id. Reads take any token; every change takes an editor's or an admin's.

| Method   | Path                               | Role   | Does                                                                                                                                             |
| -------- | ---------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET`    | `/api/v1/admin/jobs`               | any    | One page of jobs, highest priority first, then newest; `status`, `job_type`, `agent_id`, `tag`; `include_result=false` leaves each `result` null |
| `GET`    | `/api/v1/admin/jobs/types`         | any    | Each job type: what it does, whether it needs an agent, its timeout, and the JSON Schema of `params`                                             |
| `GET`    | `/api/v1/admin/jobs/{id}`          | any    | One job, with its `result` once it has finished                                                                                                  |
| `GET`    | `/api/v1/admin/jobs/{id}/coverage` | any    | What a completed scan found that no check watches ([below](#what-a-scan-found-that-no-check-watches)); needs `checks:read` too                   |
| `POST`   | `/api/v1/admin/jobs`               | editor | `{"job_type", "agent_id", "params"?, "priority"?, "tags"?}`; `201` with the queued job                                                           |
| `POST`   | `/api/v1/admin/jobs/{id}/cancel`   | editor | Cancel a job that has not finished                                                                                                               |
| `DELETE` | `/api/v1/admin/jobs/{id}`          | editor | Delete it; `204`                                                                                                                                 |
| `POST`   | `/api/v1/admin/jobs/{id}/checks`   | editor | Create checks from a scan's hosts; `201` with `created`, `skipped`, `refused` and the first `errors`                                             |

Both job types run on an agent, which picks a job up on its next heartbeat: a job without an `agent_id`, or for an agent that is not approved, is a `422`, and an unknown agent a `404`. `params` are held to the type's schema, with its defaults filled in; a key it does not take is a `422`. A scan's `subnet` is at most a `/16` and never reaches the cloud metadata range, and its `ports` are at most 1,024, each scanned once. The token's user is recorded as `created_by`. Cancelling a finished job is a `409`.

The agent writes a job's `error` and `result`, and a scanned host's name, a banner or a discover warning can carry a credential. A viewer's token reads every job with the credentials in `error` masked, as a check's are, and every text in `params` and `result` masked the same way, with any value under a key that names a secret read as `***`; the shape and the figures (addresses, ports, counts) stay. An editor's or an admin's token reads them as the agent sent them. The web UI's job panel and the MCP job tools show a viewer the same.

`checks` takes `{"kind", "agent_id", ...}` and makes one kind of check per request on that agent: `ping` (a ping check per host), `web` (an HTTP check per web port), `ssh` (a TCP check per SSH port), `database` (a TCP check per database port), `dns` (a DNS check per host with port 53 open, asking that host for `example.com`) or `tcp` (a TCP check, targeting `host:port`, per open port the web, SSH and database kinds do not cover, but for the port 53 of a host that has its DNS check; or, with `ports`, for exactly those ports wherever the scan found them open). `ports` with another kind is a `422`. `interval_seconds`, `timeout_seconds`, `retry_attempts`, `expected_status` and `verify_ssl` (web only) default to the check defaults in Settings; `tags` are set on every check made. A host whose check already exists on the agent, by name, is skipped, as is a second host that would make a check of the same name, and a host whose check a replicate or distribute check already runs on the agent under the same name, type and target. A host or port the agent reported in a shape it should not have is passed over: a `hostname` that is not a DNS hostname, that reads as an address (`10.0.0.7`, `10.7`) or that says `localhost` is dropped (the check targets the `ip`), and an `ip` that is not an IP address too. A host no check can be made for (its address is one the network protection settings block, or its check's name would pass 255 characters) is counted in `refused`, the first ten named with the reason in `errors`, and the others' checks are made. In a scan's result each host's `services` names what its ports are [known for](jobs.md). `categorized_hosts`, `hosts_by_category`, `host_categories`, `summary` and `port_aware_summary` all come from one rule: a host is in every category one of its open ports is in, so the counts agree with each other and can add up to more than the hosts found. A discovery's `suggested_scan_guessed` is `true` when the agent could not see the network's netmask and assumed a `/24`; `suggested_scan_note` says why. The hosts are read from the scan's `discovered_hosts` alone: the categories a check is made from are the server's own, and any the agent's result names itself are ignored. The agent's existing checks are read under a lock on its row, so two requests at once make each check once. A job that is not a completed `network_scan` or has no scan result is a `422`, as is an agent that is not approved, and so is a request that would make more than 10,000 checks (nothing is made).

### Checks from a scan, by template

In place of `kind`, `template` makes everything in one call, at most 1,000 checks:

```json
{
  "agent_id": "…",
  "tags": ["store"],
  "template": {
    "rules": [
      {"category": "host"},
      {"ports": [8006], "check_type": "http", "scheme": "https", "tags": ["proxmox"], "verify_ssl": false},
      {"category": "web", "expected_status": 200},
      {"category": "ssh", "interval_seconds": 300}
    ],
    "under_ping": true,
    "named_by": "hostname",
    "hosts": ["192.168.1.10"]
  },
  "dry_run": true
}
```

- A rule names a `category` (`host` for a ping check a host, else `web`, `ssh`, `database` or `other`) or `ports`, and what its checks are: `check_type` (`http` or `tcp`; left out, `http` for the `web` category, `tcp` for the rest, and for port 53 a DNS check that asks the host for `example.com`), `tags` besides the call's own, `interval_seconds`, `timeout_seconds`, `retry_attempts`, and for `http` `expected_status`, `verify_ssl` and `scheme` (`http` or `https`; left out, `https` for a port known to speak it, such as 443, and `http` for the rest). The first rule that names a port takes it. A port no rule names gets no check.
- `under_ping` (on unless you say) has each check of a port depend on its host's ping check: the one the agent has, whatever it is called, or the one made here. One that is switched off is no parent, and neither is one placed by a selector: it is down when any of its agents says so, which would quiet this one's checks.
- `named_by: "hostname"` names and targets a host by its reverse DNS name; one without a name, whose name several hosts share, or whose address is a public one (its holder chooses the name) goes by its address. The names are looked up first, for a `kind` too, for at most 15 seconds together; past that the call is a `422` and makes nothing.
- A check the agent has already, by its name (a TCP check stands for the check of a [known service](jobs.md) too, unless the rule names a `check_type`) or because one of the same type that is placed on it (its own, or a replicate or distribute check's) connects to the same host and port, is `skipped`.
- `checks` lists what was made. With `dry_run`, for a `kind` too, the answer is `200`, `checks` lists what would be made, and nothing is.

### What a scan found that no check watches

`GET /api/v1/admin/jobs/{id}/coverage` holds a completed network scan against the checks there are. It lists each host with a gap, those no check reaches first (`limit`, 1 to 1,000 hosts), with `watched_ports` and `unwatched_ports`, and counts them all.

- **What counts:** an enabled check that runs on the agent that made the scan (its own, or one placed there by a selector) and connects to the host and port. A check of another agent does not: `10.0.0.5` at one site is another machine at the next.
- **What is compared:** the host's address and its reverse DNS name, with the host in the check's settings: `connect_to` in place of the target where a check has one, a DNS check's nameserver, a database check's server. Case, a final dot and the spelling of an IPv6 address make no difference.
- **What it cannot know:** the server looks no name up, so a check whose target is another name of the host (an alias, a virtual host behind a proxy) is not seen to watch it. A reverse name is the word of whoever holds the address: one that several addresses share, or a public address's, is not used.
- **`near`** names the first ten checks that may be on it and do not count, and why: `disabled`, `other_agent`, or `name` (`nas` for a host called `nas.example.com`).

## Alerts

An alert rule is addressed by its own id. Reads take any token, and every change takes an editor's. Snoozing takes any token, as any signed-in user may snooze in the web UI. A deleted alert is not found. See [Alerts](alerts.md) for the triggers and their `trigger_config`.

| Method   | Path                                              | Role   | Does                                                                                                    |
| -------- | ------------------------------------------------- | ------ | ------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/alerts`                            | any    | One page of alerts; `is_enabled`, `is_global`                                                           |
| `GET`    | `/api/v1/admin/alerts/{id}`                       | any    | One alert, with its `notification_provider_ids` and `check_ids`                                         |
| `POST`   | `/api/v1/admin/alerts`                            | editor | Create one, with its providers and, unless global, its checks; `201`                                    |
| `PATCH`  | `/api/v1/admin/alerts/{id}`                       | editor | Change the fields sent; one left out is unchanged, one sent as `null` is cleared                        |
| `DELETE` | `/api/v1/admin/alerts/{id}`                       | editor | Delete it: it notifies no one again; `204`                                                              |
| `POST`   | `/api/v1/admin/alerts/{id}/enable`, `/disable`    | editor | Turn it on or off                                                                                       |
| `PUT`    | `/api/v1/admin/alerts/{id}/providers`             | editor | `{"notification_provider_ids": [...]}` becomes the whole set; returns `{"added", "removed"}`            |
| `PUT`    | `/api/v1/admin/alerts/{id}/checks`                | editor | `{"check_ids": [...]}` becomes the whole set of a non-global alert's checks                             |
| `POST`   | `/api/v1/admin/alerts/{id}/checks/{check}/snooze` | any    | Hold back its notifications for that check: `{"minutes"}`, 1-1440, default 15, extends a running snooze |
| `DELETE` | `/api/v1/admin/alerts/{id}/checks/{check}/snooze` | any    | Resume them now; `204`                                                                                  |

An unknown provider or check id is a `422` that names it. A global alert covers every check, existing and new, that matches its `check_filters` (all when it has none), so it takes no `check_ids` (`422`); its `check_ids` and `check_count` as read are the checks it covers now. Whether an alert is global is fixed when it is created. A replacement keeps what stays: a kept check keeps its snooze, and a kept provider keeps its mapping. A provider deleted elsewhere drops out of the alert's `notification_provider_ids`. Attaching an alert to a synthetic check, or detaching one, is an admin's (`403`).

`trigger_config` must fit `trigger_type` (`422` names the field). It is stored in the form evaluation reads, with defaults filled in:

| `trigger_type`                      | `trigger_config`                                                                                  |
| ----------------------------------- | ------------------------------------------------------------------------------------------------- |
| `status_change`, `repeated_failure` | `on_status` (default `["error"]`; must hold `"error"`), `consecutive_failures` (1-100, default 1) |
| `threshold`                         | `value` (a number, required), `operator` (`>`, `>=`, `<`, `<=`, `==`), `metric` (`latency_ms`)    |
| `ssl_cert_expiry`                   | `days_thresholds` (1 to 10 whole numbers of days, 1-365, default `[30]`)                          |
| `no_data`, `agent_offline`          | `missed_intervals` (1-100, default 3)                                                             |

Each also takes `check_filters` for a global alert: `agent_ids`, `check_types`, `check_names` (`*` and `?` are wildcards) and `tags` (a check needs all of them) and `exclude_tags` (a check with any of them is left out). A check must match every filter given, as it is when its result is evaluated; an empty list is not a filter, a filter that names an agent or tag nothing has is taken and matches no check, and a non-global alert reads none. A `trigger_config` is replaced whole, its filters included. A `PATCH` with a new `trigger_type` must send its `trigger_config`; a `trigger_config` sent alone is held to the alert's type. An alert given another trigger type starts afresh, as one switched on again does; `status_change` and `repeated_failure` are one trigger, so an outage told of goes on through a change between them. `notify_on_recovery` tells when a check is up again: an `on_status` without `"error"` is refused. A field sent as `null` is cleared (`description`, `resend_interval_minutes`, `max_resends`, the templates); a required field cannot be (`422`).

A snooze, however often repeated, ends at most a day from now; each one is logged with the token's user. Snoozing a check the alert does not watch is a `404`.

## Alerting

Whether alerting works, the alerts about LuxSwirl itself, and the address outside that is told the server is alive. [Alerting](alerting.md) says what each means. Scopes are the alerts' (`alerts:read`, `alerts:write`); the first route needs `checks:read`, `agents:read` and `notifications:read` too, and the outside watch `alerts:admin`.

| Method   | Path                                          | Role   | Purpose                                                                                                                                   |
| -------- | --------------------------------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/alerting`                      | any    | Whether anybody would be told: `in_order`, `needs_a_look` in words, and each part of it                                                   |
| `POST`   | `/api/v1/admin/alerting/starter-alerts`       | editor | Make the alerts there is none of (`201`): `notification_provider_ids`, and `alerts` for some of them                                      |
| `PUT`    | `/api/v1/admin/alerting/accepted/{finding}`   | editor | Leave a finding of `can_be_accepted` so on purpose; `uncovered_checks` needs `expected_count`, and `409` when it is another number by now |
| `DELETE` | `/api/v1/admin/alerting/accepted/{finding}`   | editor | Show it as something to see to again (`204`)                                                                                              |
| `POST`   | `/api/v1/admin/alerting/problems/{id}/snooze` | editor | Tell nobody of a problem of LuxSwirl's own for `minutes` (60, at most 1440) from now                                                      |
| `DELETE` | `/api/v1/admin/alerting/problems/{id}/snooze` | editor | Tell of it again                                                                                                                          |
| `PUT`    | `/api/v1/admin/alerting/outside-watch`        | admin  | Set the address to call (`url`), how often (`interval_minutes`) and whether (`is_enabled`); a field left out stays                        |
| `POST`   | `/api/v1/admin/alerting/outside-watch/call`   | admin  | Call it now, and say how it went                                                                                                          |
| `DELETE` | `/api/v1/admin/alerting/outside-watch`        | admin  | Forget it (`204`)                                                                                                                         |
| `GET`    | `/api/v1/admin/platform-alerts`               | any    | The alerts about LuxSwirl itself, which `/alerts` leaves out                                                                              |
| `GET`    | `/api/v1/admin/platform-alerts/{id}`          | any    | One                                                                                                                                       |
| `POST`   | `/api/v1/admin/platform-alerts`               | editor | Make one (`201`); `conditions` left out is all of them                                                                                    |
| `PATCH`  | `/api/v1/admin/platform-alerts/{id}`          | editor | Change the fields sent; `conditions` and `notification_provider_ids` are replaced whole                                                   |
| `DELETE` | `/api/v1/admin/platform-alerts/{id}`          | editor | Delete it (`204`)                                                                                                                         |

`conditions` are `agent_near_limit`, `agent_losing_results`, `agent_backlog`, `provider_failing`, `job_failing` and `alerting_stuck`. The outside address is never returned, only its scheme, host and port.

## Maintenance windows

A window holds the notifications about what it covers while it is open. Scopes are the alerts' (`alerts:read`, `alerts:write`). See [Maintenance windows](maintenance.md) for what is sent after one.

| Method   | Path                                         | Role   | Does                                                                                       |
| -------- | -------------------------------------------- | ------ | ------------------------------------------------------------------------------------------ |
| `GET`    | `/api/v1/admin/maintenance-windows`          | any    | One page: those open, those to come, then those over; `state` (`open`, `upcoming`, `over`) |
| `GET`    | `/api/v1/admin/maintenance-windows/{id}`     | any    | One window                                                                                 |
| `POST`   | `/api/v1/admin/maintenance-windows`          | editor | Make one (`201`)                                                                           |
| `PATCH`  | `/api/v1/admin/maintenance-windows/{id}`     | editor | Change the fields sent                                                                     |
| `POST`   | `/api/v1/admin/maintenance-windows/{id}/end` | editor | Close it now; `409` (`WINDOW_NOT_OPEN`) when it is not open                                |
| `DELETE` | `/api/v1/admin/maintenance-windows/{id}`     | editor | Delete it (`204`)                                                                          |

```bash
curl -X POST https://luxswirl.example.com/api/v1/admin/maintenance-windows \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "Hypervisor patching", "tags": ["hypervisor"], "duration_minutes": 240}'
```

A window covers checks and agents by any of `tags`, `agent_ids` and `check_ids`, with `include_dependents` for the checks below. A one-off window takes `starts_at` (now when left out) and either `ends_at` or `duration_minutes`; a time carries its UTC offset. One with `"kind": "weekly"` takes `days` (`monday` to `sunday`), `start_time` (`HH:MM`), `duration_minutes` and `time_zone`. `show_on_status_pages` needs a `public_text`.

Every answer carries `state`, `opens_at` and `closes_at` (the present opening, or the next), and `covers_now`: how many enabled `checks`, `checks_in_part` (run by several agents, of which it covers some) and `agents` it covers as the fleet is now. At most 200 windows that are not over are kept.

## Summary reports

The weekly and monthly reports by email. Scopes are the alerts' (`alerts:read`, `alerts:write`); `preview` and `last` name checks, so they need `checks:read` too. See [Reports](reports.md) for what one says.

| Method   | Path                                         | Role   | Does                                                                                                                        |
| -------- | -------------------------------------------- | ------ | --------------------------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/summary-reports`              | any    | Every report, by name                                                                                                       |
| `GET`    | `/api/v1/admin/summary-reports/{id}`         | any    | One report                                                                                                                  |
| `GET`    | `/api/v1/admin/summary-reports/{id}/preview` | any    | What it would say now, on or off: `subject`, `text`, `html` and the same as fields in `content`. It may take up to a minute |
| `GET`    | `/api/v1/admin/summary-reports/{id}/last`    | any    | The last one made and how its delivery went; `404` before the first                                                         |
| `POST`   | `/api/v1/admin/summary-reports`              | editor | Make one (`201`); it is off unless `is_enabled` is true                                                                     |
| `PATCH`  | `/api/v1/admin/summary-reports/{id}`         | editor | Change the fields sent; `is_enabled` switches it on or off                                                                  |
| `POST`   | `/api/v1/admin/summary-reports/{id}/send`    | editor | Make it now and send it within a minute (`202`); `409` (`REPORT_UNDER_WAY`) while one asked for is on its way               |
| `DELETE` | `/api/v1/admin/summary-reports/{id}`         | editor | Delete it, with the ones made of it (`204`)                                                                                 |

```bash
curl -X POST https://luxswirl.example.com/api/v1/admin/summary-reports \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "All of it", "weekday": "monday", "send_time": "08:00", "notification_provider_id": "<id>", "is_enabled": true}'
```

`frequency` is `weekly` (with `weekday`) or `monthly` (with `month_day`). A report is about every check, or those of `tags`, or those on `status_page_id`; `scope` in the answer says which. `trouble` says what keeps it from arriving, null when nothing does.

## Notification providers

Where alerts send their notifications. Reads take any token; every change takes an editor's, as in the web UI.

| Method   | Path                                                           | Role   | Does                                                                                                                                    |
| -------- | -------------------------------------------------------------- | ------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/notification-providers`                         | any    | One page of providers; `provider_type`                                                                                                  |
| `GET`    | `/api/v1/admin/notification-providers/types`                   | any    | Each provider type, the `config` fields it takes, and an `example_payload` where it posts JSON                                          |
| `GET`    | `/api/v1/admin/notification-providers/{id}`                    | any    | One provider                                                                                                                            |
| `POST`   | `/api/v1/admin/notification-providers`                         | editor | `{"provider_type", "friendly_name", "config", ...}`; `201`                                                                              |
| `PATCH`  | `/api/v1/admin/notification-providers/{id}`                    | editor | Change the fields sent; a `config` sent replaces the stored one whole                                                                   |
| `DELETE` | `/api/v1/admin/notification-providers/{id}`                    | editor | Delete it: it is sent nothing again; `204`                                                                                              |
| `POST`   | `/api/v1/admin/notification-providers/{id}/enable`, `/disable` | editor | Turn it on or off                                                                                                                       |
| `POST`   | `/api/v1/admin/notification-providers/{id}/test`               | editor | Send it a test notification now, marked as one; with `?check_id=` it carries that check's latest result; returns `{"success", "error"}` |

A provider's `config` holds its credentials: an SMTP password, a webhook URL whose path can itself be the credential, request headers. A viewer's token reads every provider with `config` set to `null`; an editor's reads each value that can hold a secret as `***`, and a webhook URL as its scheme and host with `/***` for the rest. Send a hidden value back in a `PATCH` and the stored one is kept, so a config can be read, edited and sent whole; one that also changes `post_url`, `hostname`, `port`, `security` or a `Host` header, or turns certificate checks off, must send every secret in full (`422`), so a kept password never goes to another server. A `config` that does not fit its type is refused, and a field cannot be set to `null`. A `rate_limit_count` needs a `rate_limit_window_minutes`: an update that would leave a count with a null window is a `422`. A failed test's `error` names the HTTP status, never the endpoint's URL.

## Insights

Answers that read across checks, agents and alerts, for any token whose scopes grant each family it reads.

| Method           | Path                                                | Needs                                                 | Returns                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ---------------- | --------------------------------------------------- | ----------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`            | `/api/v1/admin/checks/outages`                      | `checks:read`, `notifications:read`                   | The outages of the last `hours` (1-168, default 24), those going on first and then the newest, `limit` (1-200, default 50) of them: when each began and ended, its `state` (`over`, `ongoing`, or `unknown` when nothing has reported since), its error, whether somebody was `told`, what a maintenance window held (`held_by`), who is on it (`acknowledgement`), how many notifications there were and at most 5 of them |
| `GET`            | `/api/v1/admin/checks/recurring-outages`            | `checks:read`                                         | The checks whose outages of the last `days` (1-31, default 7) [repeat on a schedule](outages.md#outages-that-repeat-on-a-schedule): its `period_minutes`, the `times` they begin by the clock of `time_zone` (the server's own when left out), how many `outages` kept it, how many were `missed`, and their `typical_duration_seconds`                                                                                     |
| `GET`            | `/api/v1/admin/checks/failed-results`               | `checks:read`                                         | The failed results of the last `hours` (1-168, default 24) that match `error_contains`, `error_kind`, `error_type` or `http_status`, [by check](outages.md#what-failed-with-this-error), the one that failed last first, in pages: how many, the first, the last, and the newest one's error. `agent_id`, `check_type`, `tag` and `search` say of which checks                                                              |
| `GET`            | `/api/v1/admin/checks/uptime-report`                | `checks:read`, and `status_pages:read` by status page | [Uptime, outages, downtime and the 5 worst checks](outages.md#an-uptime-report) over `days` (7, 30 or 90, default 30) of each tag, status page or check (`group_by`: `tag`, `status_page`, `check`), the lowest uptime first, in pages; `prefix` and `tag` say which. `outages_known_since` is later than `since` where the results outages are read from are gone                                                          |
| `POST`, `DELETE` | `/api/v1/admin/checks/{id}/outages/acknowledgement` | `checks:read`, `alerts:write`                         | Say that you are [on the outage](outages.md#im-on-it) that goes on, or that nobody is (`204`). Both take the outage's `started_at` as it was read (`DELETE` in the query), and an outage that is over is a `409` (`OUTAGE_NOT_ONGOING`). `POST` answers who is on it and since when, the first who said so                                                                                                                  |
| `GET`            | `/api/v1/admin/checks/fleet-health`                 | `checks:read`, `agents:read`                          | What needs a look now: the checks down, flapping, slower than usual or silent, and the agents in trouble, each list at most 100, with `counts` of all                                                                                                                                                                                                                                                                       |
| `GET`            | `/api/v1/admin/checks/{id}/alerts`                  | `checks:read`, `alerts:read`, `notifications:read`    | Each alert that covers the check, whether it would tell of an outage now (`would_tell`), what holds it back, its providers and its last notification                                                                                                                                                                                                                                                                        |
| `GET`            | `/api/v1/admin/checks/suggested-parents`            | `checks:read`, `jobs:read`                            | The checks to have depend on their machine's ping check, and the dependents whose parent pings another machine; `agent_id` for one agent's                                                                                                                                                                                                                                                                                  |

An outage is a check's failing results in a row. A replicate check's agents each speak for themselves, and their failures that overlap are one outage. Any other check runs in one place at a time, so an outage that goes on through a failover is one. One that began before the window is dated from its first failure, looked for as far back as results are kept (for a replicate check in the last 14 days, and further back unless very many failed), or from its first notification from before the results kept, unless the check came back after that. `start_known` is false when it may have begun before `started_at`, by [one rule](outages.md) whatever `hours` is. `counted_all` is false when there was more than one answer holds, or than could be read in time: it is then made from the newest. A viewer reads an outage's error as they do a result's.

### Suggested parents

A check that depends on its machine's ping check keeps quiet while the machine is down. `suggested-parents` changes nothing; it returns:

- `suggestions`: a ping check, the checks to `add` under it (each with no parent, enabled, and on the machine it pings), and `dependent_ids`, the whole set to send to `PUT /checks/{parent_id}/dependents`. That call takes its locks and judges chains and synthetic checks as ever; `needs_admin` marks a synthetic check, which only an admin attaches.
- `not_possible`: a check whose chain would loop or grow past 8.
- `parent_elsewhere`: a dependent whose parent pings another address than its own, as when a service moved, with the ping check of its own host if there is one. `parent_unsure` lists those where one of the two is a name, and nothing says whether they are one machine.

The checks compared are of one agent, and not placed by a selector. Hosts are compared as written, as above; an address and a name are one machine only when the agent's last completed network scan found them together (`matched_by: "scan"`). A name that now leads to another machine is not noticed.

## Notification logs

| Method | Path                              | Role | Returns                                         |
| ------ | --------------------------------- | ---- | ----------------------------------------------- |
| `GET`  | `/api/v1/admin/notification-logs` | any  | One page of notification attempts, newest first |

Filters: `status` (`pending`, `sending`, `retrying`, `sent`, `failed`, `rate_limited`, `deduplicated`, `suppressed`; the first three are awaiting delivery), `alert_id`, `notification_provider_id`, and `search` over alert, provider and check names. Each row's `error_message` has every URL in it cut to its host, and its `check_target` is shown as the token's role reads a target: an editor's with any credential masked, a viewer's as its scheme, host and port. `message` is what the notification said, or was to say: its `headline`, status, error and the alert's own text, every address in it cut to its host. It is null on one sent before the server kept messages.

## Status pages

Reads take any token; every change takes an editor's, as in the web UI.

| Method   | Path                                    | Role   | Does                                                                                                |
| -------- | --------------------------------------- | ------ | --------------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/status-pages`            | any    | One page of status pages by name; `is_public`                                                       |
| `GET`    | `/api/v1/admin/status-pages/{id}`       | any    | One page, with its items in display order                                                           |
| `POST`   | `/api/v1/admin/status-pages`            | editor | `{"name", "slug", "description"?, "is_public"?, "status_bar_minutes"?, "filter"?, "items"?}`; `201` |
| `PATCH`  | `/api/v1/admin/status-pages/{id}`       | editor | Change the fields sent; `description` or `filter` sent as `null` is cleared                         |
| `PUT`    | `/api/v1/admin/status-pages/{id}/items` | editor | `{"items": [...]}`: the page's items become exactly these, in this order                            |
| `DELETE` | `/api/v1/admin/status-pages/{id}`       | editor | `202` with a `status_page_delete` job; poll `/api/v1/admin/maintenance-jobs/{id}`                   |

A new page is private unless `is_public` is `true`; a public page is open at `/status/{slug}` to anyone, signed in or not. A slug is the letters a-z, digits, hyphens and underscores, stored lower-case; a taken one is a `409`. A `PATCH` or `PUT .../items` that arrives while another change of the same page is in progress (from the web editor or another token) is refused with `409` `STALE_PAGE` and changes nothing: send it again. A delete waits for that change instead. `status_bar_minutes` is one of `30`, `60`, `120`, `240`, `480`, `1440` (default `30`). The page's own `filter`, `{"agent_id"?, "tags"?}`, holds for every filter group besides the group's own; what is listed by hand is not filtered. Of an agent deleted since, the filter groups show nothing; an `agent_id` no agent has is refused when it is set.

An item is either a check, `{"type": "check", "check_id"}`, or a group, `{"type": "group", "name", "collapsed"?, "sort_by"?, "sort_direction"?}` with exactly one of `checks` (the check ids it lists) or `filter` (`agent_id`, `check_type`, `tags`, `exclude_tags`, `search`: the checks matching each field given when the page renders; for `tags`, a check that has, or whose agent has, any one of those listed, not all of them; one that has, or whose agent has, any of `exclude_tags` is left out; `search` matches a check's name or its target's scheme, host and port, never its path, since everyone who opens the page is shown the same checks). A group with `collapsed` `true` is drawn closed until a visitor opens it. A check is a page's own item at most once (`422`), though groups may show it too. `sort_by` is `manual`, `name`, `status`, `latency` or `uptime`; `sort_direction` is `asc` or `desc`. A page holds at most 500 items, a group lists at most 1,000 checks, a page names at most 10,000 checks in all, and a page holds at most 10 groups with a `filter`; a create past one of these is a `422`. A filter group shows at most 1,000 of the checks it matches when the page renders, with the number it leaves out, those that are down first. A page stored past 500 items, 10,000 checks, 10 filter groups or 1,000 checks in a group (the web editor once had no limit) can be written back with what it holds, reordered or changed, but never grown (nor may one stored with a check repeated repeat more): a `PUT` of more items, checks or filter groups than it already holds, or of a longer group past 1,000 checks, is a `422`, and only its first 10 filter groups show their checks. A check or agent id that does not exist is a `422`, and nothing is written. The delete job is refused when it runs if its owner is no longer an active editor or admin.

## Settings

The runtime settings the web UI's Settings pages show, addressed by key. Every route takes an admin's token.

| Method | Path                                   | Does                                                                                                               |
| ------ | -------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `GET`  | `/api/v1/admin/settings`               | Every setting by key; `category` (`check`, `alert`, `system`, `job`, `metrics`, `database`, `general`, `security`) |
| `GET`  | `/api/v1/admin/settings/{key}`         | One setting: `type`, `value`, `default_value`, `validation`                                                        |
| `PUT`  | `/api/v1/admin/settings/{key}`         | `{"value"}`: set it                                                                                                |
| `POST` | `/api/v1/admin/settings/{key}/reset`   | Set it back to its `default_value`                                                                                 |
| `POST` | `/api/v1/admin/settings/metrics-token` | `201` with a new `/metrics` bearer `token`, shown only now; the old one stops working                              |

A value must be of the setting's `type` (a number is not a string, and `true` is not a number) and meet its `validation` (`min`, `max`, `enum`); anything else is a `422`, and nothing changes. Setting or resetting a setting applies what it governs, as the web UI does: a `database.*` retention or compression setting moves its TimescaleDB policy, and `general.timezone`, `general.date_format` and `general.time_format` change how dates are shown. `metrics.bearer_token` is generated, never set to a value (`422`): it reads as `********` when set and `""` when not, with `generated: true`; a reset clears it, so `/metrics` refuses every token until a new one is generated. A stored rate limit that is not a limit (saved before limits were checked) is not applied: it reads with `applied: false` and `in_effect` holding the limit the server applies instead, until an upgrade resets it to the environment's limit; every other setting reads `applied: true`.

## Scheduler

The scheduled jobs the web UI's Scheduler page shows, addressed by `job_key`. Every route takes an admin's token.

| Method | Path                                             | Does                                                                        |
| ------ | ------------------------------------------------ | --------------------------------------------------------------------------- |
| `GET`  | `/api/v1/admin/scheduler/jobs`                   | Every job: its schedule, state and run statistics                           |
| `GET`  | `/api/v1/admin/scheduler/jobs/{job_key}`         | One job                                                                     |
| `GET`  | `/api/v1/admin/scheduler/jobs/{job_key}/history` | Its newest runs, newest first; `limit` 1-200 (default 50)                   |
| `POST` | `/api/v1/admin/scheduler/jobs/{job_key}/enable`  | Turn it on, scheduled from now; turning on a job already on changes nothing |
| `POST` | `/api/v1/admin/scheduler/jobs/{job_key}/disable` | Turn it off                                                                 |
| `POST` | `/api/v1/admin/scheduler/jobs/{job_key}/run`     | Run it now and answer when it ends, with the job's `output`                 |
| `POST` | `/api/v1/admin/scheduler/jobs/{job_key}/reset`   | Clear its retry count and failures, and turn it on                          |

A run is recorded in the job's history either way. A run that fails is still a `200`: its `status` is `failed` and its `error` says why. The history shows a run from its start, as `running`; one cut off by a restart of the server reads `failed`, with no `duration_seconds`, and counts as no failure of the job. `average_duration` is the mean `duration_seconds` of the job's recorded runs (kept 90 days), `null` before the first. A job runs once at a time: asking to run one while a run of it (scheduled or by hand) is in progress is a `409`. An unknown `job_key` is a `404`.

## Users

User accounts, addressed by id. Every route takes an admin's token. No response carries a password or its hash.

| Method   | Path                                      | Does                                                                                            |
| -------- | ----------------------------------------- | ----------------------------------------------------------------------------------------------- |
| `GET`    | `/api/v1/admin/users`                     | One page of users; `role`, `is_active`, `search`                                                |
| `GET`    | `/api/v1/admin/users/{id}`                | One user                                                                                        |
| `POST`   | `/api/v1/admin/users`                     | `{"username", "password", "role"?, "full_name"?, "is_active"?, "must_change_password"?}`; `201` |
| `PATCH`  | `/api/v1/admin/users/{id}`                | Change `role`, `full_name` (`null` clears it), `is_active`, `must_change_password`              |
| `DELETE` | `/api/v1/admin/users/{id}`                | Delete the user; `204`                                                                          |
| `POST`   | `/api/v1/admin/users/{id}/reset-password` | `{"new_password", "must_change"?}`: the user's sessions and API tokens end                      |
| `POST`   | `/api/v1/admin/users/{id}/unlock`         | Clear the user's failed sign-ins and lock                                                       |

A new user must change their password at first sign-in unless `must_change_password` is `false`. A password must meet the policy under Settings > Security (`422` otherwise); a taken username is a `409`. A role change ends the user's sessions. A change or delete that would leave no active admin is a `409`, and no one deletes their own account (`422`). A password reset counts against `security.password_reset_rate_limit` per token as well as the API's own limit.

## OpenAPI document

`/api/v1/admin/openapi.json` describes every admin-API route, with the bearer scheme declared. It is served to any token holder in every environment, so a client generator or an AI agent can read it. The app-wide `/docs` and `/openapi.json` stay off in production.

## Audit log

Every request a valid token makes is recorded, whatever its answer: the user and token, the method, the route as it is declared (`/api/v1/admin/checks/{check_id}`, never the ids in the path), the status, how long it took, and the caller's address and client name. The query string and the body are never kept. A request without a valid token is not recorded. Requests are kept 90 days.

| Where                                                      | Who        | What it shows                                                                                                                           |
| ---------------------------------------------------------- | ---------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| **Settings** → **API Activity** → **Admin API requests**   | Admins     | Every user's requests, filtered by window (1, 7, 30 or 90 days), route, user, token and outcome (succeeded, failed, denied: 401 or 403) |
| **My Account** → **API Activity** → **Admin API requests** | Every user | The requests made with their own tokens, never anyone else's                                                                            |

## Rate limit

Each token may make `security.admin_api_rate_limit` requests (default `300/minute`, env `SECURITY__ADMIN_API_RATE_LIMIT`). The budget is one for the whole API: every request a token authenticates spends it, whatever route it names and whatever the answer (a `403` or a `422` counts as a `200` does). It is per token, not per address, so several scripts behind one address do not share it. Past it, a request gets `429` with `Retry-After`, and is not listed in API Activity.

The budget is asked before the token is looked up, so a revoked token whose budget is spent gets `429` until it has room again, then `401`. The requests of one token are looked up one after another, however many are sent at once, so one script's burst does not hold up other users, pages or agents. One that cannot be let in within 45 seconds gets `429` with `Retry-After: 2`; it has spent one request of the budget all the same.

A password reset also has a stricter limit of its own.

The reports that read days of results (`outages`, `recurring-outages`, `failed-results`, `uptime-report` and `fleet-health` under [Insights](#insights), and a summary report's `preview` and `send`) are read four at once, whoever asks. One more waits up to ten seconds for its turn, and is then a `503` (`REPORTS_BUSY`) to send again later.
