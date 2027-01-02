# Security Policy

This document outlines LuxSwirl's security model, known vulnerabilities, and responsible disclosure policy.

______________________________________________________________________

## Reporting a Vulnerability

### Responsible Disclosure

**Please report security vulnerabilities privately**. Do NOT open public GitHub issues for security concerns.

**Contact**: reach the maintainers privately through [www.luxardolabs.com](https://www.luxardolabs.com).

**Include in your report**:

1. **Vulnerability description**: What is the security issue?
1. **Impact assessment**: What can an attacker do?
1. **Steps to reproduce**: Detailed reproduction steps
1. **Proof of concept**: Code, screenshots, or video
1. **Suggested fix**: If you have a proposed solution (optional)

### Response

LuxSwirl is open source and maintained on a best-effort basis — there's no guaranteed response SLA. Reports are acknowledged and triaged as soon as the maintainers can, and a fix is released and disclosed once one is available.

______________________________________________________________________

## Supported Versions

| Version | Supported              |
| ------- | ---------------------- |
| 1.0.x   | ✅ Yes (current)       |
| 0.9.x   | ⚠️ Security fixes only |
| < 0.9   | ❌ No                  |

______________________________________________________________________

## Security Model

### Designed For

- ✅ Self-hosted deployments (single organization)
- ✅ Trusted environments (internal networks)
- ✅ Known users (vetted team members)

### NOT Designed For

- ❌ Multi-tenant SaaS
- ❌ Public-facing deployments
- ❌ Untrusted users

______________________________________________________________________

## Known Security Considerations

### 1. Synthetic Checks (Arbitrary Code Execution)

**Risk**: HIGH\
**Status**: ⚠️ BY DESIGN

Synthetic checks execute arbitrary Python code. Administrators can run any code on agent hosts.

**Mitigations**:

- Admin role required — enforced in the core services (`CheckCoreService`, `CheckDependencyCoreService`, `AlertCoreService`, `AgentCoreService`), not only in the web layer, for every change that reaches a synthetic check: create, edit, clone, move, enable or disable, delete (one, in bulk, or with its agent), its dependency, and the alerts on it. Each is judged on the checks as committed while no write can be making one of them synthetic: every write that leaves a check synthetic on an agent (a synthetic create, a retype, a move), and every judged write of single checks, holds that agent's lock to its end (a bulk job instead holds the rows it may change and judges them again), so a check being made synthetic at that moment is waited for and judged as synthetic (an alert change is refused as busy instead). A synthetic check placed by selector (replicate or distribute) runs on every agent its selector matches, so an editor's rename, retag or approval that would move one is refused, judged under one server-wide placement lock that every write that changes where such a check runs (create, clone, edit, delete, bulk modify or delete, agent delete, import) holds. An editor's pause, disable or archive of an agent, and an editor's delete of an agent that owns no synthetic check, stay with editors even when they hand a distribute synthetic check to another agent of its pool: the check stays within the pool its selector names, which an admin set. An editor's delete of a plain check that a synthetic check depends on stays with editors too, by every path (single, bulk, agent delete): it clears that dependency (ON DELETE SET NULL), which changes only when the synthetic check's notifications are suppressed, never where or what its script runs.
- Running one when asked (trying a script before it is saved, or a saved check now) is an admin's too, enforced in `CheckRunCoreService` for the web, the admin API and MCP alike, and judged again as the agent takes the run: one asked for by an admin since demoted or disabled, or with an API token since revoked or expired, does not run. A script being tried runs as it was judged, encrypted while it waits and cleared once taken; a saved check is read again then, and one made synthetic after an editor asked is not run.
- A shared script (Settings → Scripts) is code on every agent the checks naming it run on, so making, changing, deleting and choosing one is an admin's in the same way. A change of its code is made under the placement lock and the lock of each agent that owns such a check, and its form says how many checks and agents it reaches.
- AST validation (blocks obvious attacks) — hardening, **not** the access control.
- Audit logging
- UI warning banner
- Containment on the agent host: the shipped `compose.yml` runs the agent with no Linux capabilities, a read-only root filesystem and memory and process limits, and gives it none of the server's secrets. See [Recommended deployment hardening](#recommended-deployment-hardening).

**Authorization model**: Synthetic checks are created and changed through the web UI, the admin API (`/api/v1/admin`) and the MCP server (`/mcp`), each acting as a user with their RBAC role (`viewer`/`editor`/`admin`). Over the admin API and MCP, the admin's token must also grant `checks:admin`; an admin's "Read and write" token is refused as an editor is. The agent protocol (`/api/v1/agent`) offers no route that creates or changes checks.

**Recommendations**:

- Only use in trusted, self-hosted environments
- Vet admin accounts carefully
- Review synthetic check code before deployment

### 2. Status Page Custom CSS

**Status**: ✅ NOT SUPPORTED

Public status pages take no custom CSS. A page's stored `config` is never written into the page as CSS or markup, so a value in it (an old row, an import, a direct database write) cannot add a `<style>` or close one, and the page's CSP refuses inline style as well (§5).

### 3. Data Protection

**At Rest**:

- ✅ Password hashing (bcrypt)

- ✅ Admin-API tokens stored as SHA-256 hashes only, shown once at creation

- ✅ Traces carry no secrets: what a span may hold when it leaves for an OpenTelemetry collector is a list of attributes, each held to a shape (`apps/shared/tracing.py`). No target, connection string, header, body, script, answer, token or error text is on it, a database statement goes without its values, and neither a check's target nor a webhook is told of a trace ([OpenTelemetry](docs/user-guide/opentelemetry.md))

- ✅ Check credentials kept from viewers: the check forms (which edit the stored connection string and synthetic script) are editor-only, a viewer, and the `/metrics` `target` label, read a check's target as its scheme, host and port alone (`app/core/target_origin.py`, a parser rather than a list of credential forms, which never ends), an editor's pages and alert notifications (every provider's) mask any credential in it, and a notification any in the error it quotes; a viewer reads a result's error with its credentials masked and the check's own target and DNS nameserver cut the same way, and a synthetic run's error as the type of what failed alone (`Synthetic check failed: TimeoutError`, a name only from a fixed vocabulary) with its metrics as figures alone, since what a script reports quotes the pages it opened, whose paths can carry a credential (`app/core/synthetic_result.py`); a run is synthetic when its check is or ever was synthetic, its metrics carry a synthetic section, or its error starts as the agent writes a synthetic failure, so retyping a synthetic check does not reveal its old runs, and a run whose metrics were cut to the size note reads as `Check failed` with at most its type; the per-agent check export, which keeps every stored value so an import recreates the checks, is admin-only (`apps/shared/credential_mask.py`)

- ✅ Credential encryption (Fernet AES-128)

- ⚠️ A failed HTTP or JSON check can keep the first 4 KB of the answer, switched on per check by an editor and off by default. It is stored unencrypted for as long as raw results are, and read by editors and admins, never viewers

- ⚠️ The last 4 KB a heartbeat's job sends with a call are stored too, unencrypted: a failure's for the same time, going out with its alert, and every call's until newer ones have taken its place (1,000 calls and 1 MiB of text for each heartbeat), beside the address it came from. Credentials of the forms LuxSwirl knows are masked first; editors and admins read it, never viewers

- ⚠️ A heartbeat group's key is on every host of the group. It can call the group's heartbeats and make new ones, up to the group's limit, and nothing else; whoever has it can say that a job of the group ran. It is stored as a hash and encrypted, shown to editors, hidden in logs and the audit, and replaced or revoked in the group's panel

- ⚠️ The mail login and the webhook of an agent that watches the server ([Emergency Alerts](docs/user-guide/emergency-alerts.md)): the password, the webhook's address and its signing secret come from the agent container's environment, are taken out of it as the agent starts, so no process it starts holds them, and are in no report or log line. Use a login that can only send: an app password of a mailbox can read it too. The container's configuration still holds them, as it does the registration key, and a synthetic script written to read that could: script validation refuses the plain ways, and is hardening rather than a barrier (§1)

- ✅ Header values and bodies of http and json checks are encrypted with the check, shown to editors alone, hidden in the MCP audit and left out of an export unless asked. A redirect to another address carries none of them (`apps/agent/app/checks/_request.py`)

- ✅ No line the MCP library writes to the server's log holds anything of a message, at any level (`apps/backend/app/core/library_log.py`), and no request line: the web server's access log is off unless `LOG__MODULE_LEVELS` or `LOG_MODULE_LEVELS` turns it on (`{"uvicorn.access": "INFO"}`), and then holds each request's path and query as sent, with known credentials masked. A `Host` header the server does not serve is named in the log, cut short

- ✅ Stored secrets (`docs/user-guide/secrets.md`): a value is encrypted as the check credentials are, and no page, API, MCP or export answer has a field for it. It is sent only to an agent the secret names, for a check whose use of it was judged when it was saved, and the agent sends it only to an address the secret names, judged on the address its client connects to

  - An agent is given none while a person has been shown its key (`agents.api_key_shown_at`), while authentication is off, or while its server's address is plain HTTP to another machine
  - **A synthetic script can read every secret its agent holds**, since it runs in the agent's process, and can send it anywhere. A secret is withheld from an agent that has a synthetic check unless its `allow_scripts` is on
  - A check that is tried is judged as a save is, and its body waits with the reference alone: the value is put in as the agent takes the run
  - **An editor who may use a secret can act as it** at its addresses, and can learn it from one that repeats what it is sent. Off by default
  - The agent masks a value in results and log lines, in the encodings a server commonly repeats. That is for accidents: it does not stop someone who chooses what the server answers

**In Transit**:

- ✅ HTTPS required for external agents
- ⚠️ Internal Docker network unencrypted (localhost only)

### 4. CSRF Protection

LuxSwirl does **not** use CSRF tokens. Cross-site request forgery is prevented by browser-level cookie controls instead:

- Session cookies are set with `SameSite=Lax` — modern browsers (Chrome 80+, Firefox 79+, Safari 13+, all 2020+) refuse to attach the cookie to cross-site `POST` / `PUT` / `PATCH` / `DELETE` requests, defeating CSRF before the request reaches our backend.
- Session cookies are set with `Secure=True` in production, restricting them to HTTPS.
- Session cookies are `HttpOnly`, so JavaScript on a compromised page cannot read or exfiltrate them.
- Agent-protocol endpoints (`/api/v1/agent/*`) authenticate via `Authorization: Bearer <key>` headers, not cookies — browsers never auto-attach those cross-site, so those endpoints are CSRF-immune by design. The admin API (`/api/v1/admin/*`) is the same: it takes a user's API token as a bearer header and ignores the session cookie.
- Content-Security-Policy includes `frame-ancestors 'none'`, preventing the application from being embedded in malicious iframes.

This is the same model used across Luxardo Labs FastAPI portals. Token-based CSRF (the older pattern) added significant code complexity without meaningfully improving on what browser cookie attributes already provide.

**Operator responsibility:** make sure your reverse proxy terminates HTTPS in production. Without `Secure=True` cookies, an attacker on the same network could downgrade the connection. The `session_cookie_secure` setting must be `True` for any deployment exposed beyond localhost.

### 5. Content-Security-Policy (`unsafe-eval`)

**Status**: ⚠️ BY DESIGN

The CSP `script-src` is `'self' 'unsafe-eval'`: scripts load only from the app's own files, and an inline `<script>` or `on*=` handler is refused, so an injected one does not run. `'unsafe-eval'` remains because Alpine.js (standard build) and htmx `hx-on` evaluate expressions written in template attributes, so a template injection that reaches one of those attributes can still execute script. `style-src` is `'self'`: a `<style>` block or `style=` attribute in the page is not applied, so injected markup cannot restyle it, and no template carries one (scripts still set styles through the CSSOM). The primary XSS defense remains Jinja2 auto-escaping and not rendering untrusted HTML.

### 6. Network Protection (SSRF)

**Status**: ✅ ENFORCED

Health checks and webhook notifications make outbound requests to operator-supplied targets, which is a Server-Side Request Forgery surface. The most sensitive target is the cloud-metadata endpoint (`169.254.169.254`), which on AWS/GCP/Azure serves the instance's IAM credentials — the classic SSRF prize (e.g. the 2019 Capital One breach).

- **Cloud-metadata / link-local is blocked by default** (`169.254.0.0/16`, IPv6 `fe80::/10`, AWS's IPv6 metadata address `fd00:ec2::254`, Alibaba Cloud's `100.100.100.200`, Oracle Cloud's (Classic) metadata address `192.0.0.192`, Azure's WireServer `168.63.129.16`, and the IPv6 metadata servers of Google Compute Engine `fd20:ce::254`, Oracle Cloud `fd00:c1::a9fe:a9fe` and Akamai / Linode `fd00:a9fe:a9fe::1`), including every IPv6 form that carries an IPv4 address a translator can reach (IPv4-mapped, IPv4-compatible `::/96`, SIIT `::ffff:0:0:0/96`, 6to4, NAT64 `64:ff9b::/96`, local-use NAT64 `64:ff9b:1::/48` read at each RFC 6052 prefix length, Teredo's server and client, and an ISATAP interface id `::5efe:a.b.c.d` under any /64), and every host a database URL connects to (a PostgreSQL comma host list, `host` and `hostaddr` parameters, and localhost for a URL that names no host). A database URL whose hosts a driver could read another way is refused at save and on the agent, whatever the settings: one with no `//` after its scheme or holding a control character, or a PostgreSQL URL holding whitespace, more than one `@` before its hosts, a `service` parameter, or a host that is not a plain name or a bracketed IPv6 literal with no scope. A check already stored with such a URL keeps its other settings editable, and its result names the refusal until the URL is rewritten. An address naming more than 16 hosts (a PostgreSQL host list) is refused the same way, before any is looked up, and so is any URL whose host cannot be read (`http://[::1]x@host/`), whether a check's or a notification provider's: another reader could find a host in it that nobody vetted. On the agent this range is always enforced regardless of the server toggle.
- **Private and internal networks are *allowed* by default** (`security.block_private_networks`, default off): RFC 1918, IPv6 unique-local, loopback, 0.0.0.0, CGNAT and local-use NAT64 (`64:ff9b:1::/48`, whose translation is the network's own), because monitoring LAN hosts is the intended use. With the block on, a PostgreSQL URL naming a unix socket (`?host=/run/postgresql`, or a `%2F` path as its host) is refused too, at save and on the agent: the socket is the host's own, as loopback is. Operators in hardened environments can switch this on; the agents enforce it too, from the checks list and every heartbeat response.
- **Validation runs in two places**: on the server when a check or webhook is created/updated (every address a check connects to: its target, a DNS nameserver, a database connection string; the lookups run in a thread, so a slow nameserver stalls no other request), and **again on the agent at fetch time** — immediately before each connection, and on every redirect hop for HTTP/JSON checks. The fetch-time check is what defeats DNS-rebinding and HTTP-redirect bypasses: a target that resolves to a safe IP at create time but later resolves (or 3xx-redirects) to the metadata endpoint is blocked at the moment the agent would connect. Ping, TCP, HTTP/JSON and database checks connect to the exact address they vetted (TLS still verifies the name), so nothing resolves the name again in between; a host with both an allowed and a blocked address is reached on the allowed one, but for a database check, which is refused when any address of a host it names is blocked. A DNS check asks a nameserver given as an address. Check traffic never uses a proxy from the agent's environment, which would resolve the name out of the policy's reach.
- **`connect_to`** on an http or json check is an address dialled in place of the target's name. It is judged as a target is, at save and as the agent dials, and its connection is never one another check could be handed.
- **Webhook and Home Assistant notifications** are judged when the provider is saved and again on every connection: the server resolves the name once, refuses a blocked address, and opens the socket on an address that lookup vetted (`app/notifications/providers/_vetted_http.py`, on `shared/ssrf_http.py`), so a name that rebinds after the save reaches nothing. The cloud-metadata range is always refused for them, whatever its setting; private networks follow `security.block_private_networks`. Their traffic never uses a proxy from the server's environment.
- **An email provider's mail server** is held to the same: judged when the provider is saved and at every send, the connection opened on an address that send's own lookup vetted (`app/notifications/providers/_vetted_mail.py`), and TLS still checks the certificate against the server's name.
- **Network scan jobs** sweep a subnet the operator chooses, so they are held to a different line. A scan never reaches the cloud-metadata / link-local range: a subnet that overlaps it, directly or through an IPv6 form that carries it (IPv4-mapped, 6to4, NAT64), is refused when the job is created and again on the agent before any probe. A scan is not held to `security.block_private_networks`, because sweeping private networks is what it is for. Network discover jobs read the agent's own interfaces and gateway; they take no target.
- **Trust note**: like synthetic checks, an admin can disable the toggle or run a synthetic check to reach any address — SSRF protection is a guardrail against *editors* (and against the rebinding/redirect bypass), not against the trusted admin.

**Bulk preview**: the web form's preview fetches each http URL from the server, an editor's request, so it is held to the same settings: a URL saving would refuse gets no connection and says so in its row, the connection opens on the address that was vetted (`shared/ssrf_http.py`, the agent's http and json checks' transport), a redirect is reported and not followed, only the status reaches the row (never what the target sent), and one preview checks its first 100 URLs, 20 at a time. The preview never connects to an address that is not one host on the public internet (private, loopback, CGNAT, link-local, multicast, the special-purpose ranges such as benchmarking and reserved, PCP and TURN anycast, which the server's own gateway answers, and any of these carried in an IPv6 form), whatever the settings allow: that is the server's own network, not the agent's, so such a row says the agent will test it, and a name with a public and a private address is probed on the public one. A URL naming over 8 hosts is not looked up, a form over 10,000 lines is refused before any row is named, and each signed-in session may preview 30 times a minute (the form also drops a preview still in flight when the next is sent). Lookups share 20 threads across all previews, so a slow nameserver can turn other previews' rows to `Timeout` until its lookups end, which affects previews only.

**Database checks** look each host up on the checks' own threads and give the driver a vetted address to dial (`apps/agent/app/checks/_vetted_driver.py`): every host of a PostgreSQL list in turn, and one from `PGHOST` in the agent's environment too. A unix socket is not looked up. See `docs/reference/settings-reference.md` → Network Protection (SSRF).

______________________________________________________________________

## Security Best Practices

### For Administrators

- ✅ Use strong passwords (20+ characters)
- ✅ Deploy behind HTTPS reverse proxy
- ✅ Enable firewall (restrict to trusted IPs)
- ✅ Rotate agent and registration keys every 90 days
- ✅ Review synthetic check code carefully

### For Deployments

- ✅ Run the agent with the [recommended hardening](#recommended-deployment-hardening)
- ✅ Give the agent only its own variables, never the server's environment file
- ✅ Use Docker secrets for credentials
- ✅ Restrict database to localhost
- ✅ Enable PostgreSQL SSL (if remote database)
- ✅ Regular backups
- ✅ Keep LuxSwirl updated

### Recommended deployment hardening

A synthetic check runs an admin's Python in the agent container. The trust model above accepts that; these settings limit what such a script, or any compromise of the agent, can reach on the host. The shipped `compose.yml` applies all of them to both agent services (`luxswirl_agent` and the `standalone-agent` profile), and an agent compose file of your own should carry the same block:

```yaml
services:
  luxswirl_agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.3
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    read_only: true
    tmpfs:
      - /tmp
      - /app/logs:uid=1000,gid=1000,mode=0700
    mem_limit: 4g
    pids_limit: 4096
    volumes:
      - agent_data:/app/data
      - agent_reports:/app/reports
    environment:
      LUXSWIRL_SERVER_URL: "https://luxswirl.example.com:9000"
      LUXSWIRL_AUTH_KEY: "${LUXSWIRL_AUTH_KEY}"
```

| Setting                                | What it does                                                                                                                                                                                                                                                                                                                                                                                               |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cap_drop: [ALL]`                      | The agent holds no Linux capabilities. It needs none: Chromium runs with `--no-sandbox`, and `ping` uses an unprivileged ICMP socket. Docker allows that on a bridge network (`net.ipv4.ping_group_range`); with `network_mode: host` the host's own value applies, so check it covers the agent's group (`sysctl net.ipv4.ping_group_range`, e.g. `0 2147483647`).                                        |
| `no-new-privileges:true`               | No process in the container gains privileges through a setuid or file-capability binary.                                                                                                                                                                                                                                                                                                                   |
| `read_only: true` + `tmpfs`            | The image filesystem is immutable, so nothing can persist a change to the agent's code. Writable: `/tmp` (Chromium's profile, sockets and traces), `/app/logs`, and the two volumes.                                                                                                                                                                                                                       |
| `/app/data` and `/app/reports` volumes | `/app/data` holds the agent's encrypted credentials, their key and the liveness stamp; `/app/reports` holds the pending-report store and the checks cache, so the offline queue outlives a recreated container.                                                                                                                                                                                            |
| `mem_limit`, `pids_limit`              | A runaway script cannot exhaust the host's memory or fork without bound. Each synthetic check running at once takes about 200 MB and 80 processes, so the shipped `4g` and `4096` hold about 15 (traces in the `/tmp` tmpfs count against the memory too); past the limit Chromium is OOM-killed and those checks fail. The shipped file reads `AGENT_MEM_LIMIT` and `AGENT_PIDS_LIMIT` from `.env.<env>`. |
| `environment:` list, no `env_file`     | The agent receives only the variables it reads. Never hand it the server's environment file: that file holds `SECURITY__FIELD_ENCRYPTION_KEY`, `SECRET_KEY` and the database password, which a synthetic script could read from its own process environment.                                                                                                                                               |

The agent encrypts its credentials and its checks cache under a random key generated once per install, kept in `/app/data/agent_encryption.key` (mode 0600). A copied credentials file or checks cache cannot be decrypted without it, and no two installs share it. The key sits on the data volume beside the credentials, so it protects a copied file, not a copied volume: the data volume is protected by the host's file permissions, not by that encryption. The checks cache on the reports volume is protected by a key that is not on that volume.

______________________________________________________________________

## Database Access

In an install made with `setup.sh`, the server signs in to its database as a role that is no superuser, and a member of no other role. It owns LuxSwirl's tables and nothing else: it can run no program and read no file on the database's machine (`COPY ... TO PROGRAM`, `pg_read_file`), create no role or database, load no extension, and read no other role's statements. The superuser's password is in `.env` and in the one-off container that migrates the database, which runs only while a release's migrations do, and not in the server's. The role can read and change everything LuxSwirl stores, so this limits what a compromised server can reach, not what it holds. An install whose `.env` names a database or a role of its own keeps it: give it one that is no superuser ([The server's database role](docs/deployment/server.md#the-servers-database-role)).

The role can also leave functions in LuxSwirl's database, and tie them to its tables. `setup.sh`, `backup.sh`, `volume.sh` and the migrations never run one as the superuser: a restore puts back what each role that is no superuser owns as that role, whatever it is called, and names the functions it finds, since LuxSwirl makes none. A person can: a query of these tables typed at `psql -U luxswirl`, or a `pg_restore` by hand, runs with every right. It can also take a name that a later TimescaleDB makes itself, which stops that update, and so an upgrade, until what it made is removed: `./setup.sh` and the database's log name it. On a database whose server may have been broken into, use `psql -U luxswirl_app`, and `./backup.sh restore`.

______________________________________________________________________

## Database Migrations

Schema is managed by Alembic. A deploy applies the migrations once, in a one-off container of the new server image, before the server starts on it (`./setup.sh`, or `docker compose run --rm luxswirl_migrate`; the repository's `make dev-deploy` and `make prod-deploy` do it themselves). The server's own start never migrates, so two replicas starting together never race a migration.

**For new deployments:** the one-off `run` populates the empty database from the baseline migration; the server's start then sets up the TimescaleDB-specific parts (hypertables, compression, retention).

**Failed migrations** exit the one-off container with its error. The deploy stops there: the server is not started on the new image, and a running server keeps running the build it ran.

**Backups before upgrades:** any LuxSwirl release that ships a new migration should be tested against a copy of your database before applying to production.

______________________________________________________________________

## Contact

- **Security issues**: report privately through [www.luxardolabs.com](https://www.luxardolabs.com) — please don't open a public issue.
- **General questions**: [GitHub Discussions](https://github.com/luxardolabs/luxswirl/discussions)
