# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

<!-- Maintainer-only working notes (roadmap, internal tooling, operational
     snapshots) live outside the repo and are imported below. The import is a
     no-op for anyone who doesn't have the file (e.g. public clones). -->

@~/.claude/projects/luxswirl.md

<!-- luxarch:claude-pointer asset v19 - DO NOT edit this marker line; it is how repo.claude_pointer_present knows your copy is current. Re-emit with `luxarch --emit claude-pointer`. -->

## How to work here (fleet conduct — read the standard, not just this block)

**`luxarch --doc FLEET-AGENT-CONDUCT-STANDARD` — read it in full before your first change.** It is the one home for *how* agents work in this fleet. This block is a pointer plus the handful of rules that get broken most; it is not a summary and does not replace reading it.

**`luxarch …` is a Docker image, not a host command.** Run `luxarch --doc X` as `docker run --rm -v <checkout>:/repo -w /repo <image> --doc X`, where `<checkout>` is the absolute path of the checkout you are in, written out (your issue's worktree when you are in one: inside a worktree Claude Code refuses a mount computed at run time, such as `"$PWD"`), and `<image>` is the Makefile's pinned `LUXARCH` image (set from `LUXARCH_VERSION`). There is no host install, and the pinned version is the one this repo's rules and docs match. `luxlint …` and `luxaudit …` are the same, with `LUXLINT` and `LUXAUDIT`.

**Which agent are you?** In a repo that hosts a luxios app (a nested `apps/ios/` with its own `CLAUDE.md`, beside the backend), there are two agents. If this machine has no Docker (`command -v docker` prints nothing), you are that app's agent: read its `CLAUDE.md` first, follow the iOS reading below, and leave the root guard gates (`make check`, the luxarch, luxlint and luxaudit images) to the backend agent. Never look for a Docker binary to install.

**Run `/fleet-start` at the start of every session and after every compact.** It rehydrates from LuxPM and restates the session rules.

**Report the result, not the mountain.** No "heavy", "multi-hour", "the big one", no narrating difficulty. Done + next in one line, with numbers.

**Decide; do not hand back a menu.** Whether to ask the owner is decided by the **class of action**, never by how confident you feel:

- **Ask** — deleting anything; changing scope; a deferral/allowlist/exemption; publishing outward (pushing another repo, a force-push, a history rewrite); a genuine product fork where the choice is taste, not correctness.
- **Do it** — aligning code to a ratified standard or a guard red; anything you have evidence for that is reversible in one commit. The standard already decided; say what you did.
- **Work what you find.** A finding you can fix is fixed in that change, with its test; the only other routes are `/escalate` for another repo's guard or emitted asset and, when it is the owner's call, its own issue filed at once `on_hold` with `waiting_on: "owner: <the question?>"`; never filed `todo` for later, `dropped`, a stated limit, a self-parked `on_hold` or left in chat (the conduct standard, "Work what you find; never defer it").

**Your mandate is one objective unless the owner, or this repo's orchestrator session for them, delegates a queue.** It ends delivered (through `/wrap-up`), blocked, or with a decision needed: report it, then stop. "Continue", "do it" and "yes" grant nothing new (the conduct standard, "Mandate and completion").

**Under a queue mandate, work the guard reds in `luxarch --plan` order. Never ask which family or sweep is next.** The order is decided. An escalation covers ONE site: its family keeps going.

**Check one rule or one file with a targeted run, never a filtered full scan.** `luxarch --rule <id>` runs only the matching rules (exact or substring, repeatable). `luxarch --path <file>` (repeatable: name every file you touched in one run) runs only the per-file rules, on those files alone, in seconds, and says how many whole-tree rules it left out; `--rule <id> --path <file>` shows one rule's sites in that file. The whole repo's per-rule counts are in `.luxarch-status.json` (`make status`). A full scan piped into `grep`, `head` or `tail` is denied by the emitted `targeted-guard-run` hook.

**An owner hold is exactly as wide as the owner said.** "Hold off on X" excludes X and nothing else. It is not permission to pause, ask, or check in about anything outside X. Skip the held family, say so in one line, and keep burning down the rest.

**Under a queue mandate, end every turn that worked guard reds with `reds: N (was M)`**, plus the held families by name. A queue turn that ends on a question while N > 0, outside an ask-class, is the failure this block exists to stop.

When you do ask: **one decision per message**, the evidence that makes it answerable, your recommendation stated as one, and a question answerable in one word. **A recommendation that ends in a menu is not a recommendation** — if you rejected the alternatives, re-offering them asks the owner to redo your analysis.

**Use the fleet skills; don't improvise the procedure.** `/fleet-start` to open a session. `/wrap-up` before you call anything done (tests you saw fail before the fix, every red in touched files, docs, gate, LuxPM closed out, all with evidence). `/adversarial` to have an independent agent attack a change touching auth, tenancy, data, money, secrets or deploys. `/pin-bump` to upgrade the guards. `/escalate` when a guard is wrong. `/release` to cut a release.

**You touched it, you own it.** Edit a file for any reason and it has a mypy, ruff or luxarch red: fix every one in that file, not just yours. Never spend time proving a red predates you; fix it. Test what you changed first. **Before fixing any mypy red, read `luxlint --playbook mypy-sweep` in full.**

**Align or escalate; never route around.** A guard red is fixed by changing the code, or escalated to the guard maintainer as genuinely wrong. Never by an exemption, a `# noqa`, a deferral, or a local config. Verification is not authorization: proving something is unreferenced does not license deleting it.

**Search LuxPM for a file before you change it to clear a red.** `luxpm_list_issues(path="<path>", project=<this repo's project>, sort_by="sequence_id", sort_order="asc", limit=100)` (the `edit-history` hook reads its result and names the next page's call when there is one; on a LuxPM without `path`, `search="<path>"` with every hit read), then `git log -- <file>`. A site that is on hold for someone else (the owner, another agent, a maintainer), in another agent's work, or under an open escalation is skipped and named, never changed. A red moved to another file, or out of a rule's sight, is not fixed: `/wrap-up` compares the whole repo's per-rule counts.

**Escalations go in THIS repo's LuxPM project** — label `fleet-escalation`, title `[<guard> ESCALATION] …`, self-contained enough to forward whole. **Search LuxPM for an existing issue first** (and comment on it if found); filing a new one is pre-authorized. **Never a GitHub issue** — there is no fallback. The maintainer sweeps the label across every project and picks it up where you filed it.

**A red stays RED while its escalation is open.** The fleet does not gate CI on red. A lit red is honest; a silenced one is a lie you will inherit.

**Commit as `luxardolabs`** using the global git config, and never `git -c user.email=…`. No AI attribution in commit messages.

## Project Overview

**LuxSwirl** is a production-quality SaaS observability monitoring platform for all types of metrics developed by Luxardo Labs. It consists of three main components:

- **Agent**: Executes health checks (ping, HTTP, TCP, JSON) and reports results to the server
- **Server**: FastAPI server (agent API + web UI) with production-grade architecture (models, schemas, services, routers)
- **TimescaleDB**: PostgreSQL extension providing time-series storage with automatic partitioning and retention

The system is designed as a professional SaaS platform with:

- Complete separation of concerns (models, schemas, services, routers)
- Async/await patterns throughout for high performance
- Pydantic Settings for type-safe configuration
- SQLAlchemy 2.0 with async support
- TimescaleDB hypertables for efficient time-series storage
- A versioned agent protocol under `/api/v1/agent`
- Proper error handling and validation
- Prometheus metrics export

## Architecture

**Canonical reference:** `docs/architecture/backend.md` — read it before adding code.

### Repository layout

```
apps/                                # one self-contained component per dir (luxwx pattern)
├── backend/                         # Server + portal (FastAPI + HTMX) — its own image
│   ├── app/                         # the `app` package (app.* imports)
│   │   ├── api/v1/routers/          # JSON endpoints
│   │   ├── web/routers/             # HTMX + Jinja2 pages
│   │   ├── services/core/           # Business logic, transactions
│   │   ├── services/views/          # Template context assembly
│   │   ├── crud/                    # The ONLY place that runs raw SQL
│   │   ├── models/                  # SQLAlchemy ORM
│   │   ├── schemas/                 # Pydantic request/response
│   │   ├── core/                    # Config, security, exceptions, utils
│   │   ├── db/                      # Async session
│   │   └── main.py                  # FastAPI entrypoint (uvicorn app.main:app)
│   ├── alembic/ + alembic.ini       # DB migrations (component root, baked into image)
│   ├── tests/                       # Backend test suite
│   ├── pyproject.toml + poetry.lock # Backend deps only (no agent/browser deps)
│   ├── Dockerfile + Dockerfile.lint # Runtime image + throwaway lint image
│   └── package.json + tailwind.config.js
├── agent/                           # Health-check agent — its own (separate) image
│   ├── app/
│   │   ├── agent/core.py            # LuxSwirlAgent class
│   │   ├── checks/                  # ping, http, tcp, json, dns, mysql, postgres, synthetic
│   │   └── main.py                 # Agent entrypoint (python -m app.main)
│   ├── tests/
│   ├── pyproject.toml + poetry.lock # Agent deps only (playwright, db drivers, …)
│   └── Dockerfile + Dockerfile.lint
└── shared/                          # config, logger, url_security, subprocess_safe, jobs/
                                     # — the SSOT, overlaid on each leg's placeholder app/shared

VERSION                              # version source of truth (NOT derived from path)
Makefile                             # build/dev/prod/lint/test — everything runs in docker
compose.yml                          # the one compose file; stacks differ by env file and profile
setup.sh, backup.sh, volume.sh       # what a user runs: install/upgrade, backup/restore, a copy of the whole volume
nginx/                               # the published front (site made from luxswirl.conf.example) + proxy front
tests/install/                       # installs from the README on a clean clone (make install-test)
tests/browser/                       # a real browser over the deployed dev stack (make smoke-browser)
```

Each component is its own deployable: `apps/backend/app/` and `apps/agent/app/` are both the **`app` package**, so imports are **`app.`-prefixed** (`from app.models.foo import ...`). Shared code is imported as **`app.shared.*`**: each leg carries the 0-byte placeholder package `app/shared/` (its `__init__.py`), and the real `apps/shared` (the `[shared]` SSOT in `.luxarch.toml` and `.luxlint.toml`) is overlaid on it, baked by both images (each Dockerfile's `code` stage copies it to `app/shared` at 644/755, and production copies the code from there root-owned) and mounted by `make mypy` and `make test` (the Makefile's `shared_overlay`). Modules inside `apps/shared` import each other relatively. Because both components use the name `app`, they have separate pyprojects/pytest configs and **cannot** share one test run. One Dockerfile per component.

### Layering chain (enforced)

```
JSON API:  api/v1/routers/  →  services/core/  →  crud/  →  models/
Web UI:    web/routers/     →  services/views/ →  services/core/  →  crud/  →  models/
```

- **Routers** do HTTP plumbing only: zero business logic, zero raw SQL, zero view-context assembly.
- **Web routers** call view services only — never `services.core` or `crud` directly.
- **API routers** call core services only — never `services.views` or `crud` directly.
- **View services** assemble template context (pagination math, multi-service aggregation). One view service does not import another (except `_*.py` helpers).
- **Core services** own business logic and transactions. No raw SQL.
- **CRUD** is the only layer that runs `db.execute(...)`, `select()`, `update()`, `delete()`, `text()`.

**Naming (also enforced):** `*_router.py`, `*_view_service.py`, `*_core_service.py`, `*_crud.py`, `*_model.py`, `*_schema.py`. Files prefixed with `_` are shared helpers exempt from the naming rule (use only for genuinely multi-consumer helpers).

**Enforcement:** `make arch` runs the luxarch conformance guard (architecture rules + this repo's facts/levels in `.luxarch.toml`: raw SQL, naming, LOC limits, business logic in routers, …) plus `pyproject.toml [tool.importlinter]` (6 import-graph contracts, run as the in-repo tail). The former in-repo grep guards were migrated into luxarch; `make lint`/`make test` need no extra setup, and `make arch` skips luxarch gracefully if its registry isn't configured (see `Makefile.local.example`).

### Three-component runtime

1. **luxswirl_agent** (`apps/agent/`) — Runs health checks. Entry: `apps/agent/app/main.py` (`python -m app.main`). Pushes results to server via HTTP. Built as its own image.
1. **luxswirl_server** (`apps/backend/`) — FastAPI app: agent protocol at `/api/v1/agent`, web dashboard at `/dashboard`, Prometheus at `/metrics`. Entry: `apps/backend/app/main.py` (`uvicorn app.main:app`). Built as its own image.
1. **TimescaleDB** — PostgreSQL extension. Automatic partitioning, configurable retention, continuous aggregates. Schema lives in `apps/backend/app/models/*_model.py`; DDL helpers live in `apps/backend/app/crud/timescale_crud.py`.

### Web UI

**Stack:** HTMX (10-second polling) + Tailwind CSS 3.4 (dark-mode theme) + Chart.js + Jinja2.

**Layout:**

```
apps/backend/app/
├── web/routers/                     # HTMX/Jinja route handlers (HTTP plumbing only)
├── templates/web/
│   ├── pages/                       # Full pages
│   ├── partials/                    # HTMX swap targets
│   └── macros/                      # Reusable Jinja components
├── static/                          # css/input.css -> css/app.css (Tailwind, built in the image; gitignored), JS, images
└── services/views/                  # Template context assembly
    ├── *_view_service.py            # One per page family
    └── _dashboard_render.py         # Shared helper (underscore-prefixed)
```

The agent edit form (`PATCH /agents/{id}`) clears what it posts blank (`tags=` included) and leaves alone what it does not post; FastAPI reads a blank form field as None, so the router tells the two apart by the names in `request.form()`. A pending agent's card shows the tags it declared and how many enabled checks they select (`AgentAssignmentCoreService.count_checks_selecting`); rejected agents are listed by `?rejected=true`, as archived ones by `?archived=true`. Every web list's `page` is capped at `MAX_PAGE`, as the admin API's is.

Routers stay tiny: parse query params, call `await SomeViewService.build_*_context(...)`, hand the dict to `templates.TemplateResponse`. Pagination math, multi-service aggregation, default-from-settings fallback all live in the view service.

Panels are swapped into `#panel-container` (`base.html`); what a panel's form needs set up when it arrives (its stored tags drawn, its fields wired) goes through `onPanelForm` (`static/js/panel-form.js`), which runs at `htmx:afterSettle`: a class or style set at `htmx:afterSwap` on an element whose id the old panel had is put back by htmx. The check form posts an agent selector (`check-assignment-selector.js`) and its tags (`check-form.js`, one `tags` field a tag) only once they are changed; its edit names the agent and never moves the check (**Modify** does), and a setting the check has none of shows what the agent uses (`UNSET_RUNS_AS`, `app/core/check_config.py`) and is stored only once it differs (`left_unset`). The dependents panel posts the dependents it listed (`shown_dependent_ids`), the only ones a save detaches.

**What a role is offered:** a page draws only the links and buttons its reader's role may use (`current_user.role`; Settings, Scheduler and Database Health are an admin's), and `tests/route_smoke/test_pages_offer_what_a_role_may_open.py` walks every page as a viewer and as an editor to hold it.

**Refusals:** the web auth dependencies (`core/security.py`, `_web_redirect`) send a refused GET on with a 307 and a form with a 303, so its body is never sent again; an htmx request gets a 204 with `HX-Redirect`, which moves the whole page. One refused for its role lands on the dashboard, which says who the page is for (`ROLE_REFUSALS`). A request whose session ends while it runs (a password change or reset, a form held open by a slow body) is answered as signed out and writes nothing. The rule is one, for the web, the admin API and MCP (`app/db/commit_conditions.py`): whoever lets a request in leaves with its database session what must still hold (`require_at_commit`), and `get_db()` and `worker_session()` judge it by a statement of its own as the last thing before each commit, once what the session has yet to write is written (`_commit` flushes first), so no wait for a row comes after it. A service that commits part of a request in a session of its own (the lease of a job run by hand, a check run asked for over MCP) opens it with `session_held_to`, given what let the request in (`conditions_of`); `tests/test_sessions_of_their_own.py` counts every session opened another way, and why it needs no judging. For a web session that is its row, stamped (`last_activity_at`) and so held to the commit (`AuthCoreService.verify_session`, else `SessionEndedException`, answered by `session_ended_handler`); for an API token, that it is live and its user active with the same role (`ApiTokenCoreService.hold_to_token`, else `ApiTokenEndedException`, 401). Nothing a service does to the session drops it but `settle`, which judges it first: a transaction that ends or changes what let it in (a password change, one's own role) calls that once it holds the user's row, before it deletes a session or revokes a token; one that forgets is refused, never let through. `tests/route_smoke/test_no_web_write_outlives_its_session.py` holds every web route that writes to it.

The Status page's bulk bar and Modify panel post `BulkActionForm` / `BulkModifyForm` (`schemas/check_bulk_form_schema.py`), which refuse an unknown field. "Select all N checks" is resolved on the server from the page's own filters (`filter_*`, `partials/checks/bulk_selection_fields.html`) by the page's own query (`CheckResultCRUD._filtered`), and is refused, with nothing done, when the count differs from the one shown or passes `BULK_MAX`. A finished maintenance job that failed or skipped entries shows its counts and first errors (`job_incomplete`, `services/views/_job_status.py`) and never reloads the page.

**Static versions:** every script and stylesheet URL carries `?v={{ static_version }}` (the image's commit, or a digest of the files where none is stamped). A script that imports others is loaded from `/static/v/{{ static_version }}/js/...`, the same files under the release's own path, and names its imports relatively, so they are versioned too; every static answer is `Cache-Control: no-cache` (kept, and revalidated by its ETag).

**Features:** real-time updates (HTMX 10s polling), side-panel check details, 4h/8h/24h/3d/7d range selector, 30-minute status bars, Chart.js latency charts, URL-state filtering, configurable pagination (10–200), dark mode, responsive.

### Check System

All checks inherit from `BaseCheck` (in `apps/agent/app/checks/base.py`) which provides:

- Configuration validation
- Timer utilities for latency measurement
- Standardized result format creation

Available check types (in `apps/agent/app/checks/`):

- `ping.py` - ICMP ping checks with cross-platform command handling
- `http.py` - HTTP/HTTPS endpoint checks (the checks' shared clients keep no cookie: one a target sets is sent on that run's own redirects alone; this and `json.py` read at most `MAX_BODY_BYTES`, 32 MiB decompressed, of an answer: `_ssrf_http.py`, which holds what each of its codings gives to that limit, reads nothing past a stream's end but a further gzip member, and gives the event loop a turn every 5 ms while it unpacks; a JSON query, or what a check asserts of its answer (`assertions`, `apps/shared/check_assertion.py`, judged in `_assertions.py` and `_json_assertions.py`, the whole list as one question), is answered in the agent itself only when its shape bounds it, `quick_verdict` in `_answer_query.py`: an answer up to 64 KB, a query of plain steps, filters and the functions that read their input once, a pattern with little to repeat over; every other one runs in a child process, `_answer_process.py`, one of at most `MAX_PROCESSES` (4), and `MAX_PER_HOST` (2) for one target host, killed and reaped at the check's timeout, its cancellation or the agent's stop, held to `MAX_MEMORY_BYTES` (1 GiB), given no environment and nothing but the answer and the question, and kept for the next question while it holds little memory; one that crashes or runs out of memory is the check's failure, `invalid_response`)
- `tcp.py` - TCP port connectivity checks (`tls`, an agent feature, finishes a TLS handshake that verifies nothing and reports the certificate where an https check does, `metrics.response.ssl_certificate`, by the same `_certificate.py`)
- `json.py` - JSON API validation checks using JSONata query language (it reports of its answer what `http.py` does, by the same `_answered.py`: status, time, headers, size and the certificate, on a failure too)
- `dns.py` - DNS query checks (A, AAAA, MX, TXT, etc.)
- `mysql.py` - MySQL/MariaDB database query checks (this and `postgres.py` drop the connection past 16 MiB or 100,000 rows of an answer, `_answer_limit.py`)
- `postgres.py` - PostgreSQL database query checks
- `synthetic.py` - Playwright browser automation checks (**⚠️ Admin only - executes arbitrary code**). Its driver and browser are ended whole with the run, however it ends (`_browser_driver.py`): asked to end, then killed with every process under them, their temporary directory removed. A run whose script takes the cancel for an error of its own cannot be ended: its check is refused until it does (`CheckExecutor._end_left_behind`)

**Synthetic Check Security (IMPORTANT):**

- **Admin Role Required**: Only admins create, change, move, enable/disable or delete a synthetic check, or attach an alert to one, by any path (single, bulk, dependents, import, alert form, admin API), enforced in the core services (`CheckCoreService`, `CheckDependencyCoreService`, `AlertCoreService.require_checks`), not just the web layer. Each judges the checks as committed with no write making one synthetic in flight: a per-agent advisory lock, the synthetic guard (`CheckCRUD.hold_synthetic_guard`, taken in agent-id order before any row lock), is held to the end of the transaction by every write that leaves a check synthetic on an agent (a synthetic create or clone, a retype to synthetic, an admin's move of synthetic checks, an import with a synthetic entry), by an agent delete, and by an edit, delete or dependents change of single checks, which then hold the rows they write (and, FOR KEY SHARE, a parent they newly point a check at) in id order and judge them as held, so a check cannot move to another agent between the judgement and the write; a check found on another agent than the guard it took, and an import's overwrite of a check no longer on its agent, answer `CheckBusyException` (409); a bulk retype or move answers busy for a check that would become synthetic on an agent whose guard it does not hold; an edit looks up its endpoints before taking it, and answers busy if they changed meanwhile. A request (under the 5 s statement timeout) waits for a guard, an agent's check-names hold or the rows it judges at most 60% of that timeout (`crud/_request_wait.py`) and is answered busy when they are not free, so a long admin write holding them (an import, a bulk retype to synthetic) refuses edits and scan-made checks on that agent rather than the timeout cutting them off; a maintenance job waits for them. A write that makes a check depend on a parent (create, edit, dependents, an import's link) first holds the dependency lock on both (`CheckDependencyCRUD.hold_dependency`: each check is in one of 1,024 slots, by its id; a write of at most 128 checks, or of 1,024 for one that holds the bulk check writes lock, shares their slots and holds each check, and one of more holds their slots alone, so no number of checks fills the database's table of locks, and a write that large also keeps out some that name none of its checks), and a create holds the parent's row FOR KEY SHARE before its insert (`CheckCRUD.key_share_existing`), the order an agent delete takes (its checks, then its row), so the two never deadlock and a parent deleted meanwhile is refused as not found, and neither waits for a row while the other waits for its own. A check may depend on one that depends on another, at most `MAX_DEPENDENCY_CHAIN` (8) checks a chain and never in a loop (`app/core/dependency_chain.py`; the walks are `CheckDependencyCRUD`, one recursive statement each): every write that adds a link (a create or clone, an edit, the dependents set, an import's link pass) judges it under the chain lock (`CheckDependencyCRUD.hold_dependency_chains`), one advisory lock for the server, since two writes that share no check can close a loop between them. It is the last lock such a write takes, after the dependency locks and the rows, so its holder waits at most for its own agent's row; a write that only removes links (a detach, any delete) or sends back the parent a check has never takes it. Every delete (single, bulk, an agent's, the stale cleanup) moves the checks that depend on what it removes up to the nearest check above that stays (`CheckDependencyCoreService.move_dependents_up`, the rule in `DependencyLinks.moved_up`), which only shortens a chain, so it is judged by nobody: it holds the checks they go to FOR KEY SHARE before any row it deletes (`hold_where_dependents_go`), so two deletes in one chain wait in one direction, and before that the dependency lock on each of its checks that is in a chain (a single delete, on its check's dependents too), for a delete that removes checks both above and below another's; then the dependents in id order, and answers `CheckBusyException` (the cleanup: nothing deleted, the next run tries again) when the chain changed meanwhile. Each confirmation says how many move and where to (`told_delete`). Imports, bulk deletes of checks and agent deletes (by hand, by job, the stale cleanup), the maintenance jobs that link or remove checks whose parents or dependents can sit on another agent, run one at a time under one server-wide lock (`CheckCRUD.hold_bulk_check_writes`), taken after the placement lock and before any other; a bulk delete of checks then takes the dependency lock on every check it removes, before any row, as a single check delete takes it on its check and an import, before any entry's row, on every parent its entries name and, when it overwrites, every existing entry it will link or unlink or that is in a chain (never on one in no chain that it links to nothing), and it then holds the rows of all it overwrites in id order; a stale-agent cleanup run that cannot take the lock within its wait deletes nothing, and the next run tries again, and it keeps (and reports as `kept`) an agent owning a replicate or distribute check a live agent still runs; a write holds its parents (FOR KEY SHARE) before the rows it writes (`CheckCRUD.hold_rows`); and the database clears the dependents of a deleted check with nothing above it, or of one deleted some other way, itself (`dependent_checks` passive_deletes, ON DELETE SET NULL), on each row as it then is. A bulk enable, disable, delete or modify job holds no guard for its run: it holds the checks it may change in id order and judges them again as stored (`CheckCRUD.get_locked_by_ids`), so a refused check is never held. Before those rows it takes the dependency lock on each of them that is in a chain (`CheckDependencyCoreService.hold_chained`), as every delete does: a single delete holds its check and then its dependents, whatever their ids, and would cross it otherwise. A bulk modify gives those locks back once it holds its rows (`hold_for_long_change`, `CheckDependencyCRUD.dependency_held_for`: the connection's own locks, not the transaction's, and a connection whose block fails is closed), since it waits for no check from there, so another check may be pointed at one it holds while it runs. Reports take no guard. An alert change judges on a FOR SHARE NOWAIT lock and is refused as busy instead. Over the admin API and MCP the admin must also hold a token that grants `checks:admin`: `ApiPrincipal.actor_is_admin` is that, passed as `actor_is_admin` to every admin core service write that can reach a synthetic check, so an admin's "Read and write" token is refused as an editor is. Of an alert, only its check list is guarded: deleting, disabling, re-triggering or snoozing an alert, and a global alert's scope, stay with editors, since a notification runs no code. An agent change that alters where one runs (a rename or retag that moves the agent into or out of a synthetic check's selector, approving an agent one already matches) or deletes one (deleting an agent that owns it) is an admin's too (`AgentCoreService`); other agent edits stay with editors. A synthetic check placed by selector (replicate or distribute) reaches agents its owner's guard does not cover, so a non-admin's approval, and a non-admin's edit that changes the agent's stored name or tags (one that sends them as stored, as the web form does with every edit, takes nothing; `AgentAssignmentCoreService.apply_agent_change`), is judged under the synthetic placement lock (`CheckCRUD.hold_placement`) and then the agent's row within the request wait (`CheckCRUD.hold_agent_for_placement`: FOR NO KEY UPDATE for an edit, which a writer of the agent's checks holding it FOR KEY SHARE never holds up, FOR UPDATE for an approval), on the agent and its candidate checks read again as committed (`AgentAssignmentCoreService.placement_candidates`, read before the agent changes), so neither holds the placement lock past that wait; the placement lock is one advisory lock for the server, taken before any lock on checks or agents (names hold, guards, dependency lock, rows, the agent's row), and held to the end of the transaction by every write that changes where such a check runs (create, clone, edit, delete, bulk modify or delete, agent delete, import): a single create, clone, edit or delete of one, an admin's bulk modify or delete naming one, an admin's delete of an agent that owns one, and an import with a synthetic entry placed by selector, any overwrite import while the agent owns one, and an overwrite import whose synthetic entry may retype a check placed by selector (one stored under its name as the import reads it, or made by an entry placed by selector in the same file). A bulk enable or disable and a dependents change take no placement lock: they do not change where a check runs. Each judges again under its row locks: a single write, or an agent delete, that finds a check it holds became one without the lock held answers `CheckBusyException` (`CheckCoreService._require_placement_held`), and a bulk delete leaves such a check alone and reports it busy; a request waits for the lock within the same bound as for a guard. An editor's pause, disable or archive of an agent, and an editor's delete of an agent that owns no synthetic check, stay with editors even when they move a distribute synthetic check to another agent of its pool: the check stays within the pool its selector names, which an admin set. An editor's delete of a plain check that a synthetic check depends on stays with editors too, by every path (single, bulk, agent delete): it moves that dependency up (or clears it), which changes only when the synthetic check's notifications are suppressed, never where or what its script runs.
- **Arbitrary Code Execution**: Runs user-provided Python scripts using `exec()` with Playwright
- **AST Validation**: Scripts validated to block obvious attacks (eval, exec, os, subprocess, etc.)
- **Security Audit Logging**: All operations logged with `SECURITY AUDIT` prefix
- **UI Warning Banner**: Prominent security warning displayed when creating/editing
- **Results kept from viewers**: a viewer (admin API, MCP, the check panel) reads a synthetic run's error as the type of what failed alone (`Synthetic check failed: Page.goto`, `Synthetic check failed: TimeoutError` from the agent's `metrics.synthetic.error_type`, else `Synthetic check failed`; a name only from the fixed vocabulary in `apps/shared/playwright_names.py`) and its metrics as figures alone (status, durations, timing marks, steps as `Step N`), since what a script reports quotes the pages it opened, whose paths can carry a credential (`core/synthetic_result.py`). A run is synthetic when its check is or ever was (`Check.ran_synthetic`, set by the `check_type` validator and never cleared) or its metrics carry a `synthetic` section, or its error starts as the agent writes a synthetic failure (`SYNTHETIC_ERROR_STARTS`; a run whose metrics were cut to the size note keeps only that) (`target_origin.is_synthetic_result`), so a retyped check's old runs stay hidden; any other run whose metrics are the size note reads as `Check failed` with at most its type (`shown_failure`), since nothing left in it says a script did not write its error. Any other result whose agent named its failure (the report's `error_kind`, a `CheckFailureKind` from `apps/shared/check_error.py`, set by each check, sent beside its category `error_type`, one of the six `CheckErrorType` values every release takes; a success carries neither, and no error) reads as that kind's label (`core/check_failure.py`), the server's own text, and a history bucket does when every failed result in it has one; a result with none (an older agent's) has the check's own target and nameserver cut to their origin, every other URL in it to its host, and credentials masked. The report reads a kind it does not know as none, never refusing the result, and the server stores the kind in `check_results.error_kind`, plain text read leniently (`stored_kind`), and the category in `error_type`, so a server rolled back a release stores and reads every result; the admin API serves both, as `error_kind` and `error_type`. Its screenshots and traces are an editor's. Editors and admins read results whole. One is opened only through its own result and check: the check panel (`result_id`, `CheckDetailViewService._chosen_run`; the run selector, `CheckResultCoreService.list_recent_runs`), `GET /api/v1/admin/checks/{id}/results/{result}/artifacts/{artifact}` and the MCP tool `get_check_artifact` (both `AdminCheckResultCoreService.get_artifact`), which sends a screenshot as an image only when an assistant can take it (`app/core/png_image.py`) and its address otherwise
- **Container containment**: `compose.yml` runs both agent services with `cap_drop: [ALL]`, `no-new-privileges`, a read-only root (tmpfs `/tmp` and `/app/logs`, volumes `/app/data` and `/app/reports`), `mem_limit`/`pids_limit` (`AGENT_MEM_LIMIT`, `AGENT_PIDS_LIMIT`), and an explicit `environment:` list (`x-agent-environment`) with no `env_file`, so no server secret (`SECURITY__FIELD_ENCRYPTION_KEY`, `SECRET_KEY`, `DATABASE__URL`) reaches a script. SECURITY.md, "Recommended deployment hardening"
- **Trusted Environments Only**: Designed for self-hosted, single-organization deployments
- **NOT Multi-Tenant Safe**: v1.0 requires Kubernetes pod isolation for managed SaaS
- See `SECURITY.md` for complete security model and threat analysis

**The agent's process limit:** the image's entrypoint is `tini -s`, since a browser's processes are left to the container's first process to clear and Python clears none. `_process_limit.py` reads the container's own figures (`pids.current`, `pids.max`, `pids.events`): the watchdog warns once at 80% (`HealthMonitor._watch_process_limit`), and a check that could start no process or thread fails with the kind `agent_no_process`, in plain words, for a synthetic check too when the limit refused one during its browser's start.

**What a check calls itself** (`checks/_user_agent.py`, the one place): http and json checks send `LuxSwirl/<agent version>`, a default of the checks' shared clients that a `User-Agent` of the check's own replaces; a browser check's context has the browser's own with that at its end, which leaves its client hints as they are.

**JSON Check Details:**

- Uses JSONata (jsonata.org) for querying JSON responses
- Full Uptime Kuma compatibility - queries can be copied directly from Uptime Kuma
- Supports advanced queries:
  - Simple paths: `data.users.name`
  - Array indexing: `data.users[0].name`
  - Quoted keys (for keys with dots): `printers."printer.with.dots".status`
  - Wildcards: `printers.*.status`
  - Filters: `printers[status="online"]`
  - Functions: `$count(printers)`, `$sum(printers.*.page_count)`
  - Predicates: `printers[page_count > 1000]`
- See https://jsonata.org for full query syntax
- Playground available at: https://try.jsonata.org

**Heartbeats** (`HeartbeatCoreService`, `docs/user-guide/heartbeats.md`): a check of type `heartbeat`, which no agent runs. Its job sends a `POST` to `/api/v1/ping/{token}` (or `/fail`) when it ends, and the scheduled job `check_heartbeats` stores a failed result for each call that did not come by its deadline (`heartbeats.due_at`: the period plus the grace after the last call), once a period while it lasts, so alerts, recoveries, history and uptime read it as any check. No deadline is missed before a whole grace since this server process started, nor while the check is disabled. One enabled again, by any path, is waited for a whole period and grace from then (`HeartbeatCRUD.wait_afresh`, run by each write that enables a check). Its health is what its last result said (`heartbeats.last_success`, read by `current_result()`), however old that is, until the next deadline or a disable. While one is down, the same job judges its alerts again each minute on its newest result (`AlertDecisionCoreService.judge_again`), so a resend, or an outage a snooze or a rate limit held back, waits for no further result; an alert's `consecutive_failures` counts as 1 for a heartbeat; its first result since it was enabled starts each covering alert afresh. A scrape shows it from the same row (`MetricsCollectorCoreService._show_heartbeat`). The end of what a job sends with `/fail` (4 KB, `core/job_output.py`: read as a stream for at most 10 s with no database connection held, made plain text, masked by `core/job_log_mask.py`; 60 an hour an address, `PING_OUTPUTS`, a failure past that stored without it) is its failed result's `response_data`, an editor's to read, and `NotificationContext.job_output` in its alert: the job's own words, as text, never in a subject. The address takes `POST` alone, so a link preview never says a job ran; a call that finds its check held by a delete is a 503 (`HeartbeatBusyException`), never the 409 other writes get, which `curl --retry` does not send again; its token (`luxswirl_hb_`, `core/heartbeat_token.py`) is looked up by hash, kept encrypted and shown to an editor. Wrong addresses are counted per client, right ones per token (`core/rate_limit.py`). The results belong to one built-in agent row (`Agent.is_server`, made on first need, stored as disabled): `AgentCRUD` leaves it out of every list, count and lookup. v1's check schemas hold the types an agent runs (`AgentCheckType`, `schemas/check_type_schema.py`), so the check routes and `list_checks` leave heartbeats out and answer 404 for one by id; `/api/v1/admin/heartbeats`, the MCP heartbeat tools and the web's own form serve them (`AdminHeartbeatCoreService`). The generic check paths refuse one what it has not (`CheckCoreService._require_own_settings`): an agent's setting, a move, a clone, a parent or a dependent.

**Synthetic scripts and what they are given** (`apps/shared/script_params.py`): `run_check(page[, target[, params]])`, by those names; the agent gives as many as the script names, `params` being the check's `script_params` with its `script_secrets` as `params.secrets`. A run given a secret captures no screenshot and no trace, and keeps no artifact its script returns. A check runs its own `script_code` or a shared script named by `script_ref` (`SharedScriptCoreService`, `shared_scripts`, `checks.script_id` ON DELETE RESTRICT), never both (`services/core/_check_script.py`); the agent is served the shared code as `script_code`. Reading shared scripts is an editor's, writing them `actor_is_admin`'s, under the placement lock, the synthetic guards of the agents owning its checks and the script's row, which a save naming it holds FOR SHARE. `script_id` is the link and `script_ref` a name that means nothing without it: a release before the feature leaves the link when it gives a check a script of its own, and a downgrade the name, so each start settles both (`settle_links`). `script_takes` in `check_config` is derived at each save: with it, or any of the three settings, the check needs the agent feature `script-params`.

**What an http or json check sends** (`headers`, `body`, `connect_to`; `apps/shared/request_settings.py`, the rules both sides read): kept in the encrypted `check_config`, a viewer reads values and body as `***`, the MCP audit hides them, and an export leaves out each value but a bare reference to a secret, named in `left_out`, unless `with_credentials`. A replace import keeps such a value (`CheckExport.with_kept`) for the address and agents the check has alone: an entry that changes them is refused while a literal value it neither gives nor clears would be kept. The agent (`checks/_request.py`) puts a secret in as the request is built, sends the headers to the target's own address and to the same host moved to https alone, follows a redirect elsewhere without them, and refuses one that would take a body or a secret there. `connect_to` is dialled in place of the target's name (judged by the SSRF rules at save and at the dial); such a request, and one with a secret, goes out on a client that keeps no connection (`client_for`), since a pooled one is known by the name alone. The certificate then shown is that connection's. `Host` and the framing headers are refused. An answer to a request with a secret is masked before anything judges it.

**Check runs** (`CheckRunCoreService`, `docs/user-guide/checks.md`): a check run once because someone asked, `test_check` for a body that is not saved and `run_check_now` for a saved one (admin API `/checks/test`, `/checks/{id}/run`, `/checks/runs/{run_id}?wait=`; MCP; the form's Test and the panel's Run now). It is no job: it waits in `check_runs`, its body and result encrypted, the body cleared as the agent takes it. The answer to a report or a heartbeat says one waits (`check_runs_waiting`); the agent (`apps/agent/app/agent/check_runs.py`) claims it and goes on asking for 5 minutes, each claim held open by the server up to 20 s with no database connection held (`AuthenticatedAgentIdNoSession`), in two places of its own beside the checks' slots, of which one user's runs hold one at most (`_next_of_each_user`), so a waiting run is given up only after what may go before it (`_given_up_at`, 30 minutes at most), and one in the hands of an agent that restarted ends at its first heartbeat (`end_lost_runs`). A claim whose agent has closed its connection is handed nothing (`api/_caller_gone.py`, which listens, since `request.is_disconnected()` loses it behind a `BaseHTTPMiddleware`). Only an enabled saved check's run is stored: the agent answers its first attempt, then retries and reports it as any run. A synthetic one is an admin's (`actor_is_admin`), judged as it is asked for and again as it is taken, and any run asked for with a token since revoked or expired is not run. A body not saved is copied into the run; a saved check is read again as the agent takes it (`_saved_form`), and one moved, or made synthetic, meanwhile is not run. A body not saved is handed over with the settings a save would store (`pack_config`), an agent that cannot judge a check's statuses or assertions is refused as at a save, and a failed answer stays with a run whose check keeps it alone (`keeps_answer`, `core/kept_answer.py`), read there by editors. It runs on the one agent named, so it takes no guard and no placement lock. A user has at most 5 runs open on an agent (counted under an advisory lock) and 4 requests held open; one past that is answered at once. An agent needs the `check-runs` feature. Read by who asked, or an admin, their role and token judged again at each look of a held request (`_require_still_reads`).

**Maintenance windows** (`docs/user-guide/maintenance.md`): one-off or weekly (`core/maintenance_schedule.py`, pure: weekly starts by the wall clock of its zone, elapsed durations), covering checks and agents by tag, agent or name, `include_dependents` for all below (`MaintenanceCoverCoreService.cover`, one statement while none is open; `Cover` answers who holds a check, an agent or a result at a moment). A decision a window holds writes no `notification_logs` row, which would make the outage look told: `MaintenanceHoldCoreService.note` keeps a `maintenance_holds` row instead, only where a notification would have been sent, read by `what_happened` and `explain_alerts` as `maintenance: <name>`. A result measured inside a window is held whenever it is decided. The decision worker looks every 5 s for holds nothing holds any longer (`uncovered_at`, so closing, editing, ending and deleting a window are one case) and, once the agents' last results from inside are in (`MaintenanceHoldCoreService.due`), judges each check's newest result again with what the window hid as a `CutOff` (`AlertDecisionCoreService.judge_released`); a result decided before that is judged with it too, the last words of the agents still waited for left out (`settling`). Of a replicate check, a covered agent's failures are held and its siblings' told, and no recovery goes out while it still fails (`CheckView.away`). A row decided before the window is put off at its claim (`notification_logs.held_by`), never suppressed as a snooze does, and goes out after it unless what it tells of is over or a later row says it. While no result says how the check is since it was last changed, by an active agent that runs it (`spoken_for`: a check or agent switched off over the window's end, one edited since its last run, a heartbeat waited for afresh), the hold stays owed and is judged with the check's next result; of several agents, one that has not run it since is kept a hold of its own (`keep_for`), so its old result is no news. The silence pass notes what it holds and ends its own holds. A hold whose alert is snoozed for the check as the window closes waits for the snooze's end (`MaintenanceHoldCoreService.of_check`), and that alert alone judges nothing of the check until then (`resting`). The edit form posts the `updated_at` it was drawn from, and a window changed or ended since refuses it (`StaleMaintenanceWindowException`, 409). A status page shows a marked window's public text and times alone (`announced`), and its kept render is keyed by the marked windows' version too.

**Outages** (`docs/user-guide/outages.md`): an outage is no row. Each answer that tells of any works them out from the results through one service (`OutageCoreService`): the database gives each agent's runs of failures (`OutageHistoryCRUD.failure_runs`, which reads the failures alone, by hours, and asks for a success only inside an hour that had failures; a window is read a few days a statement), and `core/outage_span.py` puts them together. A success ends the outage of a check that is not replicate at whichever agent it came, but for one that took turns with the failing agent (one to three results in most of the gaps between its results), as the agents of a check that was replicate then did; the rule goes by the results alone, never by the check's interval, which may have been another. `KnownOutages.known_since` says how far back they are all there: when there are more runs than one answer is made from, every outage that had not ended by then is. `tests/insights/test_outages_against_results.py` holds what is read to the outages worked out from every result, over random ones: a change to the statement is judged by it. The Outages page's list is kept for 15 s a role and period (`kept_lists`; the page takes the periods it offers alone, and a request that waits for another's reading holds no connection), and one is not given once an acknowledgement was given or taken back since it was drawn. Which outages repeat on a schedule is `core/recurrence.py`'s rule, pure: at least 4 at one moment of a period, within the check's interval plus a slack, in 7 periods of 10, and too many for chance (counted in the check's runs, at which alone an outage can begin, and judged by how often it fails in the hours around, so flapping at night or in office hours is no schedule), on the clock of the zone asked for, then UTC's.

**Finding failed results** (`FailedResultCoreService`): an editor's text search is the database's, over the stored error; a viewer's is over each error as `masked_error` shows it to them, so a search never finds a result by what is hidden. `FailedResultCRUD.count_by_error` groups the results by all that reading judges by: what `masked_error` reads anew must be added there.

**The uptime report** (`UptimeReportCoreService`): uptime from `get_uptime_counts_bulk`, outages from `OutageCoreService` as far back as no result was dropped (`AggregateRefreshCoreService.results_known_from`), which it says as `outages_known_since`.

**Acknowledging an outage** (`OutageAcknowledgementCoreService`, table `outage_acknowledgements`): a row names a failure of the outage, and belongs to whichever outage holds that failure, so late results that move its start keep it and the check's next outage does not have it; one whose results of then are dropped is kept too, since nothing says that it was another's. Giving and withdrawing both name the outage by its `started_at`, and one that is over is refused (`OutageNotOngoingException`, 409). Any signed-in user gives or withdraws one, as any may snooze (`alerts:write` for a token). It changes no notification.

**Stored secrets** (`StoredSecretCoreService`, `docs/user-guide/secrets.md`): a value checks refer to as `{{secret:name}}` (`apps/shared/secret_reference.py`), as the whole password of a database check's connection string (`apps/shared/database_login.py`, the one form both sides read), or in a header or the body of an http or json check. What a check does with one is read in one place (`core/secret_use.py`) and judged by one module (`services/core/_secret_use.py`): at a save, on the held row with the secrets FOR SHARE (`judge_new`, `judge_change`, `judge_move`), recorded in `check_secrets` with whether an admin set it; and as an agent is served (`given_secrets`), where a value is withheld, with the reason the check then reports, for a use never judged, an agent the secret does not name, one whose key a person was shown (`agents.api_key_shown_at`: set with the key by a generate or regenerate, cleared when the agent recovers its own), one with no recovery secret, one a synthetic check is placed on unless `allow_scripts`, or authentication off. `AgentCheckList` is the only answer with a value. A secret closed to editors (`editors_may_use` off) has its use set by `actor_is_admin` alone: an editor's change of anything the target is sent, or that is told of its answer, is refused, and one an editor made while it was open is withheld until an admin saves the check. Widening a secret (an origin, unverified TLS, scripts) needs `secret_value` again. The agent (`checks/_secrets.py`) gives a value only for the origin about to be connected to, passes it to a driver apart from any URL, forces verified TLS unless `allow_unverified_tls`, and masks it (`apps/shared/secret_mask.py`) in every result where the executor makes it, once the result is the text it is sent as (`CheckExecutor._masked`), and in every log line (`hide_in_logs`); it names the feature `secrets` only when its server is reached over https, loopback or `luxswirl_server` (`agent/features.py`). A check run (`CheckRunCoreService`) of an unsaved body is judged by `judge_new` as it is asked for, waits with its references alone, and is given its secrets as the agent takes it (`given_to_try`); no script is tried on an agent a secret kept from scripts names (`require_scripts_may_run`), and such a secret is refused, as it is made and as a check is saved, for an agent that runs a synthetic check (`scripts_refusal`, which reloads nothing: it is asked before the save is written). Lock order: check rows, secrets by name, agents by id. The MCP argument is `secret_value`, which the audit hides at any depth.

**Alerting's own health** (`docs/user-guide/alerting.md`): `PlatformHealthCoreService` reads what is wrong with LuxSwirl itself (an agent near its container's limits, losing results or with a backlog that stays; a provider whose last sends failed; a scheduler job that fails; a queue whose oldest row does not move), and the pass that keeps problems, the Alerting page, `fleet_health`, `explain_alerts` and the alive call all take it from there, so none says all is well while another does not. The scheduler job `watch_platform` (`PlatformWatchCoreService`, each minute) writes `platform_problems`, one row an episode, opened once it lasted as long as its kind must and over once it has been gone as long, and has each `platform_health` alert tell of it once as it opens and once as it ends, by an outage's own rules (`AlertTellingCoreService`): the row's subject is `notification_logs.platform_problem_id`. A provider that fails is never told of through itself, and its end is told even when its start reached nobody. A snooze, or a window over the agent, writes no row: what still goes on is told afterwards. That trigger covers no check and is not in v1's list (`schemas/alert_trigger_type_schema.py`): `/api/v1/admin/platform-alerts` and MCP tools of its own serve it (`PlatformAlertCoreService`), and `AlertCoreService` finds none by id. `AlertingHealthCoreService` says whether anybody would be told, and makes the alerts an install lacks when asked (`core/starter_alerts.py`), never unasked. The alive call (`AliveCallCoreService`, a loop of its own in `app/background/alive_call_worker.py`, since a dead scheduler must stop it) POSTs to the one address in `outside_watches`, a credential shown by its host alone, and only while `why_not` finds nothing: the two alert loops ended a pass lately (`core/pass_beats.py`), the silence and platform jobs succeeded lately, nothing is stuck, and an alert that is on tells of an outage through a provider whose last send, and test, did not fail (`an_outage_would_be_told`). A problem whose agent, provider or job was held out, switched off or deleted ends as `is_withdrawn`, told to nobody; what a figure at its cap says (`dead_letters_ever`, a backlog's count beside its oldest) is judged so that a loss that goes on never reads as over. What an install leaves out on purpose is no finding (`AlertingChoiceCoreService`): a check an alert that would tell leaves out by its own `exclude_tags` (unless nothing at all is covered), and a finding an editor accepted (`AlertingFinding`, `accepted_findings`: no alert of a kind, or the uncovered checks by id), which comes back with one check more; the watch's pass forgets what is no longer so (`settle`), so what got better and then worse is a finding again. The alive call reads none of it.

**TimescaleDB's version** (`docs/deployment/server.md`): `compose.yml`'s `timescaledb` brings the extension to its image's version at each start, in its `entrypoint:`, on a server that listens on no network yet and runs no policy (so whatever waits for the database asks over TCP, never on its socket), since a deploy migrates beside the container that runs and recreates it on the pulled image afterwards. `alembic/env.py` (`TimescaleUpdateCoreService`) does it again before a migration, for a database that got an older one while it ran (a restore) or whose update at the start failed, which stops the upgrade there, naming what somebody made under a name that the update's own script makes, a function only where the error names it (`TimescaleUpdateCRUD.in_the_way`; the `entrypoint:` asks the same, which `tests/install/scripts_test.sh` holds); any database but `compose.yml`'s own is named in the log and left. It has to be a session's first statement, so it goes over a connection of the driver's own, and the sessions with the older version loaded are ended after it. `setup.sh` asks the pulled image for its version, and makes a backup, before the database starts on it. A policy that fails three times in a row is one `job_failing` problem, all of them together (`TimescalePolicyCoreService`, `POLICIES_KEY`), read from TimescaleDB's own views alone.

**Slowest statements** (Database Health, admin; `StatementStatsCoreService`, `docs/user-guide/database-health.md`): this database's rows of pg_stat_statements, which `compose.yml` preloads and migration 046 creates where the database lets it. `StatementStatsCRUD.support` asks the catalogue alone what is there, so a database without it costs that part of the page alone. A text is shown through `shown_statement` (`core/statement_text.py`): a statement PostgreSQL plans (its first word past comments and brackets is SELECT, INSERT, UPDATE, DELETE, MERGE, VALUES, TABLE or WITH) without its strings, numbers and comments, then through `mask_credentials`; any other by its command's name from a fixed list, never a word of the text, since PostgreSQL keeps those as typed and a value there can be a bare word. A planned one is kept as typed too when the figures were reset, or made room for, while it ran. "Counted since" is the latest of the server's own reset, the database being made (a restore makes it again) and the unlisted settings row `database.statements_counted_since`: a reset drops this database's figures alone, which PostgreSQL does not date.

To add a new check type:

1. Create a new file in `apps/agent/app/checks/` that inherits from `BaseCheck`
1. Implement the `run()` method returning a result dictionary
1. Register it in `apps/agent/app/main.py` using `agent.register_check_type()`

### Configuration System

Configuration is handled by `apps/shared/config.py` (imported as `app.shared.config`):

- Default configurations are embedded in the code (see `DEFAULT_AGENT_CONFIG` and `DEFAULT_SERVER_CONFIG`)
- Environment variables override defaults (e.g., `LUXSWIRL_AGENT_ID`, `LUXSWIRL_AUTH_KEY`, `LUXSWIRL_SERVER_URL`)
- Configuration can also be loaded from YAML/JSON files via `--config` flag; the file's keys overlay the defaults
- At startup the agent holds that effective config to `validate_config` and to `server_origin` (`apps/agent/app/main.py`) and exits 1, naming what is wrong, when either refuses it; `--validate-only` runs the same validation, with or without `--config`, and exits 0 or 1 without starting
- The `get_config(type)` function returns config for "agent" or "server"

**The server's database role** (`DatabaseRoleCoreService`, `docs/deployment/server.md`): `DATABASE__URL` is the database's superuser and `DATABASE__APP_URL` the role the server signs in as, `luxswirl_app`, no superuser and the owner of LuxSwirl's tables. `alembic upgrade` given both, in `alembic/env.py` (once per deploy: `setup.sh` and a restore in a container of `luxswirl_server`, so with all an override gives that, the superuser's address passed as `DATABASE__SUPERUSER_URL`; `DEV_MIGRATE` and `PROD_MIGRATE` in compose's `luxswirl_migrate`, `scale: 0`) makes it as the superuser, takes it out of every other role, hands over each table, aggregate and TimescaleDB policy that is not its own yet, and migrates as it; without `DATABASE__APP_URL`, or with the two alike, as in the server's own container, it migrates as `DATABASE__URL`. `compose.yml` gives the server the role's address as its `DATABASE__URL`, and no superuser's password. So a migration can make no extension: one that is needed goes in `DatabaseRoleCRUD`, as `pg_stat_statements` is, and a right the server needs beyond its own tables in `DatabaseRoleCRUD.grant`. The superuser's session looks functions up in `pg_catalog` alone (`find_only_postgres_own`; `PGOPTIONS` in the scripts), since the role may make some in `public`, and calls one of TimescaleDB's there with every argument typed (`TimescaleUpdateCRUD.alter_job`). The superuser's part runs in a turn of its own (`_turn` in `env.py`), before the migrations take theirs, since an update ends every other session; a command that only reads (`current`) does none of it. A restore puts what each role that is no superuser owns back as that role, whatever it is called (`backup.sh`): never decide who the server is by who owns `alembic_version`, which the role can rename. An address an override gives the server (`DatabaseSettings.migrates_as`) is the one migrated. `setup.sh` writes `DATABASE__APP_URL` only where `DATABASE__URL` is the address it wrote itself, and only once the role is there. An older release signs in as the superuser and works on the same database.

### Reporter System

The agent uses a sophisticated batching reporter (`apps/agent/app/agent/reporter.py`):

- Results are batched before sending to reduce HTTP overhead
- Configurable batch size (`report_batch_size`, default 5000) and time interval (`report_interval`, default 10s)
- Automatic retries with exponential backoff
- **SQLite storage for failed reports** — single `reports/pending_reports.db` file with gzip-compressed payloads
  - Replaces legacy per-file JSON storage (which caused inode exhaustion during prolonged outages)
  - WAL journal mode for concurrent read/write safety
  - Automatic migration of legacy `report_*.json` files on first startup
  - Disk cap: `report_max_stored_batches` (default 10,000) prunes oldest batches when exceeded
  - Uses `asyncio.to_thread()` for non-blocking I/O (stdlib `sqlite3`, zero new dependencies)
- Background task processes stored reports when server becomes available, combined up to `report_batch_size` per POST
- **Per-result limits** (`apps/agent/app/agent/result_limits.py`): before a result is queued, and again as a stored one is read back for replay, a NUL or lone surrogate in any string or key becomes U+FFFD and any other value JSON cannot carry becomes null or its text (`sendable`, a job's result too), an over-long `error`/`response_data` is truncated, `metrics` past the server's 65,535 characters of compact JSON have their strings cut (or are replaced by a size note), and an `http_status_code` outside 100-599 is sent as null (the code goes to `metrics.http_status_code_raw`). The server validates each result on its own, so one it cannot store, or whose id another check or time has (in the report, or stored within `REUSED_ID_WITHIN`, an hour, of its results), is counted in `results_failed` and the rest of the report is kept
- **Dead letters for permanent refusals** (`apps/agent/app/agent/dead_letter.py`)
  - Only the server's own word is permanent: a 400 or 422 whose body is the app's JSON error envelope with `error` = `VALIDATION_ERROR` or `BAD_REQUEST`. That batch is not retried or stored, it goes to the `dead_letters` table in the same database (original `created_at`, `failed_at`, status, the server's error detail scrubbed by `shared/log_redaction.py` and cut to 2 KB, and the gzip payload), with an ERROR log line
  - Everything else is transient and stored for replay: network errors, 5xx, 408, 429, 401/403 (key recovery can fix auth), and any 4xx without the app's envelope, such as the trusted-host middleware's plain-text `400 Invalid host header` or a proxy's own 400. A misaddressed agent keeps its queue
  - A 413 (a proxy's body limit; the app never sends 413) splits the batch: it is sent in halves, each halved again while still refused. A single result the limit still refuses stays pending, never dead-lettered, and the split goes on past it; two refused with nothing sent stop it. What was not sent is stored as one row, refused results last (replay rewrites its row in place), and replay reads past a row the limit holds until nothing else is left
  - Replay never stops at a refused batch: a combined POST refused permanently is retried batch by batch; each one the server takes is deleted, each one it refuses moves to `dead_letters`, and a transient failure ends the pass
  - Cap: `report_max_dead_letters` (default 1,000) prunes the oldest
  - The count rides each heartbeat as `dead_letter_count`, is stored on the agent row, and shows as a yellow "N dead-lettered" badge on the agent's card when above zero
- **A damaged store stops nothing** (`apps/agent/app/agent/report_storage.py`): the file is moved aside as `pending_reports.db.damaged-<time>` (never deleted, at most three a run) and a new one started, with an ERROR; a store that cannot be opened is said once at ERROR and tried again at each use, the agent reporting without it meanwhile
- Backpressure handling: drops oldest results when queue exceeds `report_max_queue_size`

### Agent Performance Features

The agent includes several reliability features in `agent/core.py`:

- **Concurrency control**: `CheckSlots` (`app/agent/check_slots.py`) limits concurrent checks (`max_concurrent_checks`, default 200); one limiter whose size changes, so runs already waiting follow a new limit. A check whose last run still waits for its first slot is not started again (`CheckExecutor.unstarted`), said once per limit in the log
- **A check ends at its timeout**: the executor runs each attempt in a task of its own, cancels it at its timeout or at a hold, and gives its cleanup `CLEANUP_SECONDS` (2 s); past it the run is left behind and its slot freed. A check's own closes are bounded too (`_CLOSE_SECONDS`, 1 s), a MySQL connection is dropped and never closed through its cursor, and a browser run cut off captures nothing
- **Self-monitoring**: Agent reports its own health metrics periodically
- **Watchdog**: Monitors result processing and forces flush if stalled
- **Graceful shutdown**: Handles SIGTERM/SIGINT, says it is stopping (`send_shutdown_heartbeat`, with what is still on disk, said again at the end when the stop itself changed that; figures left out, by an agent that cannot read its store, or by an older agent's stop, which names no `dead_letter_count`, stay as the server knew them), and that is its last word: every heartbeat names its run (`agent_run_id`), and one of a run that already said it was stopping changes nothing (`is_from_a_stopped_run`). `stopped_at` (`app/core/liveness.py`, read from the stored `status` and `last_seen`) tells a clean stop from an agent that went silent on the card, in the admin API and in `fleet_health`; `is_online`, `luxswirl_agent_up` and the silence alerts still go by the threshold. A stopping agent is handed no job. Each run is kept, with its start and whether it stopped cleanly or went silent (`agent_runs`, `record_run` in `services/core/_agent_heartbeat.py`; the newest `RUNS_KEPT`, 200, an agent), written as a run begins or says it is stopping, never by an ordinary heartbeat; whether a run going on has gone silent is judged as it is read (`AgentRunCoreService`), and each action that holds an agent out ends its run under the row's lock (`hold_run`: silent when it had gone silent already, else unknown), which the first heartbeat of the same run after its status changed takes back; a start is never put before the run before was last heard, since an older agent's uptime goes by its host's clock (this release's by `time.monotonic()`), and runs are listed by when the server first heard of them; each start settles what an older server heard after the migration (`settle_at_start`; the card's Runs, `GET /api/v1/admin/agents/{id}/runs`, `get_agent_runs`). A stopping agent then sends the results it still holds (at most 2 s) and stores those not taken before exit; a stop asked for while the agent starts ends it before its loops start
- **Liveness stamp**: `/app/data/agent_health` is touched at each heartbeat the server accepts and every minute until the next is due, so a long heartbeat interval (up to 600 s) stays within the healthcheck's 180 s
- **Per-check intervals**: Each check can have its own interval, independent of global setting
- **Settings from the server**: every heartbeat's answer carries the agent's reporter, concurrency, watchdog and log-level settings, applied at once where they are used (`HeartbeatSender._apply_settings`); a null (cleared by an operator) goes back to the value the agent started with, and a key left out changes nothing
- **Jobs start on the server's word** (`apps/agent/app/agent/job_processor.py`): a job runs only when its start notice is answered `running`, so one cancelled or deleted (the server's own JSON 404) since its dispatch never runs; an answer that is not the server's (network error, 5xx, 408, 429, an unmarked 401/403, a proxy's page) is asked again over `RETRY_DELAYS` (about 4 minutes), as a job's result is sent again, and a stop or a hold cancels the waiting. A cancel does not stop a job already running
- **An agent's own alert** (`apps/agent/app/agent/emergency_alert.py`, `docs/user-guide/emergency-alerts.md`): the reporter hands each live batch to `EmergencyAlerts.note`, `unreachable` only when the server itself answered no attempt and the last made no connection or got a proxy's 502, 503 or 504 (`server_found`; one in the server's own error envelope, `is_servers_error`, is the server's answer); a listed check that fails then is posted to the webhook of the agent's environment, once in 15 minutes, and its end once, server back or not. The settings are taken out of the environment at start (`take_settings`) and hidden in the log
- **A deleted agent registers again, bounded** (`AgentRegistration.register_again_when_forgotten`): the server's 404 marked `agent-unknown` (it has no row for the agent: deleted, pending or approved, or its database reset), on a heartbeat or a checks fetch, registers the agent again as a new pending agent, the first time at once. Its credentials are replaced only once the server has taken the new registration (one the disk refuses is held in memory and saved at each heartbeat); a registration refused (a 429 from the per-address registration limit, the server unreachable) keeps them, and the first marked heartbeat after the backoff wait below tries again. A repeat waits `_REGISTER_AGAIN_WAIT` (300 s) after the last, doubling to `_FORGOTTEN_WAIT_CAP` (1 h), and only one runs at a time, so a server marking every 404 cannot make it register without end; a marked 404 two hours after the last re-registration is answered at once again. A 404 without the mark (a proxy's, a wrong route's) changes nothing: the agent runs from its check cache and retries at its usual interval. The agent runs checks and jobs only while the server's latest answer admits it (`app/agent/admission.py`, `Admission`): a heartbeat answered `approval_status` active, or checks it serves. Any other answer from the server itself holds it out: a heartbeat answered with another status (a held agent whose key was regenerated hears it there, through its recovery secret), any 401 or 403 it marked or its marked agent-unknown 404 on a heartbeat, a checks fetch or a job's start notice (`http_client.server_refused`), and a registration again. A hold drops the checks, deletes the check cache, cancels every check run in flight, discards queued jobs and cancels running ones, until the server admits the agent again. The server closes the jobs itself: every action that holds an agent out or changes its key (pause, disable, archive, reject, revoke, regenerate) fails its assigned and running jobs in the same transaction, and a delete (by hand or the stale-agent cleanup) or a revoke, after which the install registers again as a new agent, its pending ones too (`HELD_OUT_JOB_ERROR`, `JobCRUD.fail_open_for_agents`, the agent's row held first, as a result, a start or a dispatch hold it), since a held agent reports nothing more. An answer the server did not give (the network down, a 5xx, an unmarked error) changes nothing: the check cache runs only for an agent the server does not hold out. So an agent deleted while its process still runs comes back as pending: Reject it (pending) or Disable it (active; a disabled agent is refused 403, marked, so it never registers again and runs nothing), or stop its container, to keep that install out for good. The web delete confirmation of an agent last seen within its silence threshold (`seen_live`, `app/core/liveness.py`, the one rule `AgentResponse.is_online`, the agents page's dot and stale highlight, and `luxswirl_agent_up` read; the settings `metrics.agent_timeout_seconds` and `general.agent_stale_threshold_seconds` are retired, as are `system.metrics_ttl_seconds`, `system.max_history_points`, `system.agent_active_window_minutes`, `job.default_timeout_seconds` and `job.synthetic_timeout_seconds`, which governed nothing, `RETIRED_SETTING_KEYS` in `app/core/default_settings.py`, a stored row kept but never read, listed, served or set) says so and offers Reject for a pending agent or Disable for an active one beside "Delete anyway"; every confirmation also counts the replicate and distribute checks the agent owns that other agents run now, which are deleted with it and stop there too (`AgentAssignmentCoreService.count_owned_run_elsewhere`); a paused, disabled, rejected or archived agent's confirmation always warns (its refused heartbeats leave `last_seen` behind), with the usual button (`AgentsViewService.build_delete_impact_context`, `delete_impact.html`); the admin API and MCP delete as before
- **Target lookups on their own pool** (`apps/agent/app/checks/_lookups.py`): every check's name lookup, and the http check's certificate probe, runs on threads only checks use, never on the event loop or its default executor (where the heartbeat and reporter resolve the server). Each is bounded to `LOOKUP_SECONDS` (10 s; past it, the check's failed result), and a lookup in flight for a host is shared, so a site whose DNS goes slow never stalls the rest of the agent

## Common Commands

**Everything runs in Docker via the Makefile** — the only host requirements are `make` + `docker` (no host Python, poetry, or node). `make help` lists all targets, grouped. Compose **never builds**: the Makefile builds the baked images, compose runs them.

### Dev stack

The dev stack runs on the fleet's dev host (`DEV_HOST := devhost`, an ssh alias each coding machine resolves): `dev-pin`, `smoke` and the `dev-*` targets reach its docker as `DOCKER_HOST=ssh://devhost`. Its front is `nginx_dev` (profile `dev-edge`, config `deploy/nginx-dev.conf`), pinned on the dev host's `dev-edge` network, where the dev edge sends `https://dev-luxswirl.<domain>`; no service publishes a host port, and psql runs in the container (`docker compose exec timescaledb psql -U luxswirl`). `make dev-deploy` is the deploy: it publishes this commit (both images built, scanned and pushed to the private `REGISTRY` as `:sha-<commit>`), runs the migrations once in a throwaway container of the new server image (`DEV_MIGRATE`), pins `.env.dev` to it, brings the stack up and waits for every HEALTHCHECK, then runs `make smoke` against what it deployed. Each revision commits by itself and waits at most 2 s for a lock, then is run again for up to 5 minutes (`app/db/migration_locks.py`, emitted, which `alembic/env.py` hands its run to). No start migrates: the server's image starts `python -m app.main` alone, its lifespan first waits for the database (`app/db/db_wait.py`) and refuses a database not at the migrations' head (`SchemaRevisionCoreService`), and its container healthcheck probes `/health/ready` (a database ping) through the emitted `scripts/healthcheck.py`; an install applies them in `setup.sh`, and `make prod-deploy` through `PROD_MIGRATE`. A smoke FAIL fails the deploy. It refuses a dirty tree: commit first. The steps underneath stay separate, and `dev-up` does NOT build.

```bash
make dev-deploy    # publish-sha + dev-pin + smoke: the way to put a commit on the dev stack
make smoke         # probe the deployed stack: /health names the commit, CSS served, forged Host refused, auth, containers healthy, entry points import; then smoke-browser
make smoke-browser # Chromium over every page of the deployed stack, signed out and as viewer, editor and admin, then tests/browser/journeys.py (about 9 minutes)
make publish-sha   # PUBLISH ONLY: build + scan + push both images as :sha-<commit> (an already-published sha is reused, never rebuilt)
make dev-up        # START ONLY: `compose up -d` on the dev host — does NOT build; runs whatever tag .env.dev pins
make dev-pin TAG=sha-…  # point .env.dev at an already-PUBLISHED tag and restart (the rollback path)
make dev-restart   # restart the running containers ONLY — no rebuild, does NOT pick up code changes
make dev-logs      # follow logs
make dev-shell     # bash into the server container
make dev-down      # stop the stack (volume preserved)
```

Dev runs **baked images** (code COPYd in — no source bind-mounts), so a code change reaches the stack only through a build: use `make dev-deploy`. `make dev-up` alone recreates the containers onto the tag `.env.dev` already pins, and `make dev-restart` just bounces them; both run the old code. `make dev-deploy` and `make publish-sha` need `REGISTRY` and `PRIVATE_REGISTRY` (REGISTRY's host, declared private because releases go to ghcr.io) as literals in `Makefile.local`, or they refuse. `make smoke` probes `https://dev-luxswirl.$(DEV_DOMAIN)` (`SMOKE_DEV_NAME`, committed) and needs `DEV_DOMAIN` in `Makefile.local` (see `Makefile.local.example`); its authenticated probe (`/api/v1/admin/me`) runs once `.env.smoke` holds a `SMOKE_AUTH_TOKEN` line. `make smoke-browser` (`tests/browser/`: the guard's `conftest.py` and `test_pages.py`, our `journeys.py`) signs in as `smoke_viewer`, `smoke_editor` and `smoke_admin`, dev users whose passwords are in the main checkout's git-ignored `.env.smoke`, read from there by every worktree (`SMOKE_BROWSER_ENV_FILE`); from a worktree add `SMOKE_ENV_FILE=<main checkout>/.env.dev`, the deployed tag. A new page for some roles alone goes in `PAGES_FOR`, a new htmx fragment in `FRAGMENTS`; a journey leaves dev as it found it. The `luxswirl_db_data` volume persists across `down`/`up`; only `make clean-all` (`down -v`) drops it.

### Installing it (what a user runs)

A user installs and upgrades with these, and the docs name no other way with Docker. Our own prod is deployed with `make prod-deploy` (below), never by hand on the node:

```bash
./setup.sh luxswirl.example.com   # install; after `git pull`, ./setup.sh upgrades (backup first, then migrations)
./setup.sh agent <key>            # start the bundled agent with a registration key
./backup.sh [DIR]                 # database, .env, agent credentials, nginx's site; `restore <dir>` puts one back
./volume.sh copy DIR              # the whole database volume, LuxSwirl stopped; `try DIR`, `restore DIR` (a database too large for a dump)
make install-test                 # all of it, from the README, on a clean clone (INSTALL_TEST_PARTS narrows it)
```

- **A lost connection or a second Ctrl-C leaves nothing stopped:** `volume.sh` and a `backup.sh restore` put things right in a process group of their own, with no output (`unstoppable`, `failed`), since a trap's first `echo` fails on a terminal that is gone. `tests/install/terminal.py` ends a command either way.
- **Settings:** one `.env`, written by `setup.sh` with generated secrets, no `ENV` in it. `compose.yml` loads `.env${ENV:+.${ENV}}`, so only a checkout that holds several stacks names them (`.env.dev` with `ENV=dev`). `.env.example` lists every setting.
- **Fronts are profiles**, chosen by `COMPOSE_PROFILES` in `.env`: `nginx` publishes `HTTP_PORT` with the site `nginx/conf.d/luxswirl.conf` (untracked, made once from `nginx/luxswirl.conf.example`), and `proxy` runs behind the operator's own proxy with no host port (`nginx/proxy.conf.template`, `--proxy-network`, `--proxy-from`, `--proxy-address`). The proxy front answers `PROXY_FROM` alone and proxies to the server by address (`FRONT_SERVER_ADDRESS`), never by name.
- **The server believes its front alone about a client's address:** every front sits on `luxswirl-front` at `FRONT_NGINX_ADDRESS`, and `compose.yml` gives the server that address as `FORWARDED_ALLOW_IPS` (uvicorn's), so `request.client.host` is the client. `setup.sh` picks the range (one Docker finds free) and writes the `FRONT_*` lines, on an upgrade too, making the network again when Docker chose its range. The variable is required (`:?`): `docker compose` in any checkout needs it in its env file.
- **A changed front is tried for real:** nginx judges its configuration first, and when it cannot start, `setup.sh` puts the previous `.env` back.
- **The bundled agent** posts to `http://luxswirl_server:9000`, whatever `STACK_SUFFIX` is, so `ALLOWED_HOSTS` always lists `luxswirl_server`. Its data is a host directory beside `compose.yml`, mounted at `/app/data`. `BUNDLED_AGENT=0` turns it off (scale 0, so a plain `up` takes its container away) for `luxswirl_agent_standalone` (profile `standalone-agent`, the host's network), container `luxswirl_agent_host`, which takes over its data and needs `LUXSWIRL_SERVER_URL`; compose refuses both at once, and `setup.sh` and `backup.sh` act on the one `.env` names. Prod's agent is that one (`PROD_PROFILES`).
- **`make prod-deploy`** (emitted) puts a released version on a node `setup.sh` installed behind a proxy (`PROD_PROFILES := proxy standalone-agent`). Run it from a checkout of the release's tag that holds `Makefile.local` (`PROD_NODE`, `PROD_DIR`, and `PROD_DOMAIN`, from which the committed `PROD_NAME` makes `PROD_URL`, or a `PROD_URL` of its own) and `.env.prod`, the copy of prod's settings that each deploy sends over the node's `.env`: change prod's settings there. Make it the first time by copying the node's own `.env`, never from `.env.example`: its encryption key and database password must be the node's. It sends `compose.yml` and `PROD_FILES` (nginx's two files, and the `backup.sh` the node's cron runs), pulls, migrates, recreates what changed and checks `/health`. It takes no backup: run `./backup.sh` on the node first.
- The image tags in the docs equal `VERSION`: the install test's `settings` part fails until a release bumps both. `make install-test-release` runs it on the published images, from the tag.

### Build & release

```bash
make version                # show VERSION + image tags
make build                  # build both images LOCALLY as bare luxswirl-{backend,agent}:$(VERSION) (no push)
make release                # cut VERSION: refuse a dirty tree / released version / untagged HEAD, build + scan + push both :$(VERSION) to ghcr, then the GitHub Release
```

Publishing is the luxarch **image block** (v21, `IMAGES = backend agent`): one `VERSION`, both images, every image scanned before any is pushed. Version is **coded in the `VERSION` file** (not derived from the directory path) → baked via `--build-arg BUILD_VERSION` → `ENV APP_VERSION`/`LABEL version` → `settings.app_version` → `/health`. Registries: each commit's `:sha-<commit>` goes to the private `REGISTRY` (from `Makefile.local`); a release goes to `RELEASE_REGISTRY` = `ghcr.io/luxardolabs/luxswirl-{backend,agent}`. The backend Dockerfile's `test` stage (production + the dev group) is the suite's image.

### Quality & tests (all dockerized)

```bash
make lint          # luxlint: ruff, format, tests and docs rules for BOTH components (no types)
make mypy          # types, for BOTH components
make test          # backend suite: fresh test image + its own TimescaleDB per run, coverage ratchet
make arch          # architecture conformance (luxarch guard + import-linter contracts)
make api-contract  # the committed apps/backend/openapi.json is what the code generates; v1 breaks nothing in openapi/v1.json
make openapi       # regenerate apps/backend/openapi.json after an API change (commit it)
make gitleaks      # secret scan (pre-push hook runs it on the pushed commits)
make compileall    # fast syntax check (byte-compile) in docker
make install-test  # install, upgrade, backup, restore and both fronts, as the README says
make check         # every leg of CHECK_LEGS (make land-gate: those the change can reach)
make poetry-lock   # regenerate poetry.lock for BOTH components (docker; no host poetry)
```

See `docs/architecture/backend.md` for the full layering rules and naming conventions.

## Key Configuration Parameters

### Agent Performance Tuning

- `max_concurrent_checks`: Maximum checks running simultaneously (default: 200)
- `report_batch_size`: Results per batch sent to server (default: 5000). Caps both fresh in-memory batches and combined SQLite-replay POSTs.
- `report_interval`: Seconds between batch sends (default: 10)
- `report_max_queue_size`: Max results in memory before dropping (default: 5000)
- `interval`: Default check interval if not specified per-check (default: 60)

### Server Settings

- `port`: Server listen port (default: 9000)
- `metrics_ttl_seconds`: How long to keep check results (default: 300)
- `max_history_points`: Historical data points per check (default: 1000)

## API Endpoints

The JSON API has two surfaces, each with its own prefix and credential: the agent protocol (`/api/v1/agent`) and the admin API (`/api/v1/admin`). Every success body is the envelope `{"data": <payload>}` (`DataResponse`, `app/schemas/envelope_schema.py`; the agent reads it with `app.shared.agent_protocol.response_data`, tests with `fixtures.envelope.api_body`) and every error `{"error", "message", "errors", "request_id"}` (the emitted `app/web/exception_handlers.py`, installed in `main.py`; a domain error may add `detail`). The spec is committed (`apps/backend/openapi.json`, baseline `openapi/v1.json`) and `make api-contract`, a gate leg, holds it: a change that breaks the committed v1 baseline ships as `/api/v2`. Operators manage agents, checks, alerts, notification providers, registration keys, users and jobs through the web UI.

### Agent protocol (`/api/v1/agent`)

| Method | Path                                   | Auth                               | Purpose                                  |
| ------ | -------------------------------------- | ---------------------------------- | ---------------------------------------- |
| `POST` | `/api/v1/agent/register`               | Registration key                   | Register a new agent (pending approval)  |
| `POST` | `/api/v1/agent/{agent_id}/recover-key` | Registration key + recovery secret | Issue a fresh agent key to a known agent |
| `POST` | `/api/v1/agent/heartbeat`              | Agent key, or recovery secret      | Report liveness and self-metrics         |
| `GET`  | `/api/v1/agent/checks?agent_id={id}`   | Agent key                          | The checks this agent should run         |
| `POST` | `/api/v1/agent/reports`                | Agent key                          | Submit a batch of check results          |
| `POST` | `/api/v1/agent/jobs/{job_id}/start`    | Key of the job's own agent         | Report a job started (it is running)     |
| `POST` | `/api/v1/agent/jobs/{job_id}/results`  | Key of the job's own agent         | Submit a job's results                   |
| `POST` | `/api/v1/agent/artifacts`              | Agent key                          | Upload an artifact for one of its checks |

A heartbeat names the jobs the agent has in hand (`running_job_ids`), and its answer those of them that were cancelled or deleted (`cancelled_job_ids`, `JobCoreService.no_longer_wanted`: read after the agent's row is locked, never another runner's job, no statement when it runs none), at every heartbeat until the agent lets go of them; the agent cancels each (`JobProcessor.cancel_jobs`), its subprocesses with it, and sends no result.

A pending agent proves its heartbeat with its recovery secret (header `X-Agent-Recovery-Secret`) alone; the registration key never stands in for it. A heartbeat that sends no secret, one for an agent with no secret on record, and one whose secret a revoke voided (`recovery_secret_voided_at`) are refused as a wrong secret is (401 marked `recovery-secret`, budgeted). Each refused pending credential counts against that agent's registration budget (`reserve_pending_heartbeat_attempt`); a token in the agent-key format (`app/core/agent_key.py`) sent with no secret gets its marked 401 (`agent-key`) unchecked and spends nothing. Every 401 and 403 the server sends on an agent-protocol route is marked `X-LuxSwirl-Refused` (`agent-key`, `recovery-secret`, `registration-key`, else `refused`; `app.shared.agent_protocol`): each agent router declares `route_class=AgentProtocolRoute` (`app/core/agent_refusals.py`), and `tests/api/test_agent_refusals_marked.py` holds every `/api/v1/agent` route to it; the same-origin guard's 403, answered before any route, is marked `refused` on agent paths by `AgentRefusalMarkMiddleware` (same module), added just outside it. The agent treats an unmarked 401 or 403 (a proxy's, a gateway's, an older server's) as temporary and retries it at its usual interval, so an agent needs a server from its own release or later. One 404 is marked too: `X-LuxSwirl-Refused: agent-unknown` (`AGENT_UNKNOWN`), on any `AgentNotFoundException` an agent route, its dependencies or core raise (the server has no row for the agent the request names: deleted, or its database reset), marked by `AgentProtocolRoute`; a job or check not found, and a path no route matches, stay unmarked, and `tests/api/test_agent_unknown_marked.py` probes every agent route for it. The agent registers again only on that mark (`names_agent_unknown`, from the heartbeat and the checks fetch); an unmarked 404 (a proxy's page, an older server's) is temporary, its credentials kept, so against a server from before the mark a deleted agent registers again only after its credentials file is deleted. An approved agent sends its key alone: its secret never leaves it while the server accepts the key. Only after the server's marked 401 refuses the key (or a 200 says `agent_key_accepted: false`) does the heartbeat carry the secret too (`apps/agent/app/agent/heartbeat.py`). A regenerate keeps the secret, so the server answers it with `agent_key_accepted: false` and the agent recovers its new key from `recover-key`, then stops sending the secret. A revoke voids the secret too (`recovery_secret_hash` cleared and `recovery_secret_voided_at` set, `AgentKeyCoreService.revoke_agent_key`): the heartbeat and `recover-key` refuse it with a 401 marked `X-LuxSwirl-Refused: recovery-secret` (`app.shared.agent_protocol`; only that mark, never a gateway's 401, starts this), and the agent registers again as a new pending agent (`AgentRegistration.register_again_after_revoke`), replacing its credentials once the server takes that registration (one the disk refuses is held in memory and saved at each heartbeat, never registered twice) and retrying a failed registration every five minutes. Revoke, regenerate and recovery lock the agent's row (`AgentCRUD.lock`), so a recovery in flight never outlives a revoke, and once the row is locked (FOR NO KEY UPDATE, `AgentCRUD.lock_without_key`, which those locks wait for and a write of the agent's checks never holds up) `process_heartbeat` judges the heartbeat again: a key whose hash (`verified_key_hash`) is no longer the agent's is answered as refused, an agent no longer active is refused 403, and a secret whose hash (`verified_secret_hash`) a revoke cleared is refused as void. Every other agent-key request (reports, job start and results, artifacts, `GET /checks`) is judged the same way before it writes or answers: its dependency yields the key hash it checked, and core reads the agent's row FOR KEY SHARE (`AgentCoreService.require_still_admitted`), refusing a changed key 401 and an agent no longer active 403; its wait there, and a report's for the checks it names, is bounded as a request's is (`refused_past_request_wait`), so one beside a long agent delete is answered 503 (`AgentBusyException`), which the agent keeps and sends again; a heartbeat, which waits for the row itself, is answered so at the end of its statement timeout (`lock_for_heartbeat`, no statement more), and the artifacts of a result are sent again at most twice together (`BUSY_RETRY_DELAYS`), the rest dropped while the server is still busy; when the key was last used is noted without a wait (`AgentKeyCoreService.note_key_used`, SKIP LOCKED: the next request writes it), last in each request that writes, and in a heartbeat's own update; pause, disable and archive lock the row too, so none lands between that read and the commit. A report decides no alert and delivers nothing: in its own transaction it stores its results and queues each one an enabled alert evaluates (`alert_decision_queue`, `AlertDecisionCoreService.queue_report_results`), so the agent is answered when its results are stored, and an operator's pause, disable, archive, revoke or delete never waits behind a decision or a provider. The alert decision worker (`app/background/alert_decision_worker.py`, started in the lifespan) decides each check with queued results in a short transaction of its own (`AlertDecisionCoreService.decide_check`): it tries the check's decision lock (an advisory lock per check, `decision_lock_key`; a check another worker holds is left for the next pass), decides its oldest queued results (at most `RESULTS_PER_DECISION`) oldest first, each a `pending` row of `notification_logs`, removes exactly those from the queue and moves the check's cursor (`alert_decision_cursors.decided_through`) to the newest of an agent that runs the check, all committed together; a stale result is dropped undecided (`_undecided`): one no newer than the cursor, for a check one agent runs at a time, or no newer than its own agent's newest stored result that is not queued (`AlertDecisionCRUD.decided_by_agent`), for each agent of a replicate check and for an agent that does not run the check now, so one agent's stamps never hide another's outage, a pool agent never holds back a distribute check it does not run, and a delayed result never sets an alert back; an outage that was over when a cut-off agent reported it is not told, whichever of the agent's live and stored reports arrives first (`_sort_agent_results`): each report says whether it was read back from the agent's disk (`stored`), up to when a live one's results are late, could not be sent when they were due (`late_through`), and whether more is to follow (`stored_left`; `Reporter._payload`), an agent that says none of it having its results over `LATE_UNSAID` old taken as late; of a check's late results only the newest is queued, one per agent, with where they begin (`late_from`); while more is to follow the agent's results wait (`agent_backlogs.more_until`, put off by each report, `_LONGEST_WAIT` at most), so a backlog is judged whole and in order; a late one is history, never decided, once a newer result is stored (of its own agent for a replicate check it runs, of any agent otherwise), else it waits until `late_until` for one; the first result decided after the history is judged with it behind it (`CutOff`): the end of an outage told before the cut is told (`AlertEvaluationCoreService._tell_end_in`), at the first moment every agent that runs the check had last passed (`CheckOutageCoreService.first_up_between`, so no late result is taken while any agent's results of the check wait), then the one going on as a new one; an agent with results waiting speaks for nothing, so its siblings' results tell no recovery meanwhile (`CheckView.waiting`);; a sibling's results decided already are read into the view whatever their stamps; a status change is judged against the results up to it; and a recovery is sent only after the alert announced the check's outage. A check is down while any agent that runs it now has a failing latest result, however old, and up when every one succeeds (`CheckOutageCoreService.view`), and a recovery not announced is recorded as a `suppressed` row so the next outage is announced (`app/services/core/check_outage_core_service.py`); an alert that covers a check again (enabled, ticked or attached), or whose trigger type is changed to one that means another thing, starts afresh, its last outage there (a breach, a silence or a certificate's band included) followed by a suppressed row in a state of its own (`told_before`, `core/alert_state.py`; `AlertEvaluationCoreService.start_afresh`), so it announces the outage it finds, one that went on throughout included, or, when one that somebody was told of has ended, its recovery; an outage that has reached nobody and still awaits a delivery (`NotificationLogCRUD.on_their_way`) is left as it is, told once; a silence that ended meanwhile is left for the silence pass to tell its end, and an offline agent it went on watching through another check is not told again. `status_change` and `repeated_failure` are one trigger by two names: each reads the other's recorded states as its own (`core/alert_state.py`), so an outage goes on, its recovery told, through a change between them, and a recovery is judged by the outage its own row ends (`ENDED_OUTAGES`). A trigger's `on_status` must hold `error` to be saved; a stored one without it still loads. Who is told of an outage that goes on (or a silence, a breach, or a certificate's warning in its band) is decided for each provider of the alert by itself (`AlertResendCoreService.decide`, whose module states the rule, on `NotificationLogCRUD.outage_standings`; `test_reminders_in_random_timelines.py` holds it over random timelines): it is owed the first notice until one reached it, asked for or not by a resend setting, then a reminder once the alert's `resend_interval_minutes` passed, or the result's agent failed the check's `resend_notification_after` times in a row, since that provider was last told (decided, or delivered when that was over a minute later). `max_resends` counts the reminders that reached it, and a row's `resend_count` is how often its provider was told before. Nothing is decided for a provider while a row of its own waits (one a maintenance window puts off aside), nor, after one that failed for good, before `FAILED_AGAIN_AFTER` (1 h, or the interval when shorter) from when that one was decided (a first notice still owed goes along sooner with what another provider is sent); one put on the alert since is owed the first notice while nobody was told, else is told when a reminder would be due, counted from the newest that reached any provider, or along with what another is sent; a rate limit with no room, a snooze and a window put it off and count for nothing. One decision can hold a first notice for one provider and a reminder for another (`SendDecision.told`); a silence or platform pass asks again for room as it records each (`with_room`). The recovery goes to every provider when the outage reached anybody, else it is recorded as suppressed. The log's purge (`NotificationLogCRUD.delete_older_than`) keeps, of the state an alert last recorded of a subject, each provider's newest row and its newest that reached somebody, and nothing of an outage that has ended since, or that would read as part of the next (`_episode` names one state alike under both triggers' names). A parent mutes its dependents, at any distance down the chain, only while it is enabled and was down as the dependent's result was measured (`ParentOutageCoreService.of_result`, at most eight statements however long the chain; the log row names the furthest one up): on an agent that runs it now, its last run begun by then, the run after that or its newest failed, none older than the parent's silence threshold before then, or its last run passed on a retry that had not ended yet (a run is stamped with its start and reports its last attempt; `metrics.attempts` and `apps/shared/check_retry.py` say when it passed). A result of the dependent's own agent is compared by that agent's clock, never through its lag. So a dependent still failing at its next result after the parent is back is told; one that is disabled or silent mutes nobody and hides none above it; and one that came back before `RETURNS_HELD` (3) results of the same run of failures (its newest 200, or as many, ten at least, as the checks above ran 100,000 times since: `_oldest_read`) holds that run no longer (`ParentOutageCRUD.returns_counted`, asked only of a run of more failures than that; it goes back from return to return, and reads `metrics` only of runs that passed since the tenth newest). An agent may depend on a check another agent runs (`agents.depends_on_check_id`, set by `AgentAssignmentCoreService.apply_agent_change`, which holds the check's row before the agent's; moved up by `move_agents_with` in the transaction of a single delete, and by `move_agents_up` in a delete that runs as a job, the last thing before it goes through the results, in a session of its own committed at once and held to what let the request in, since an agent cannot heartbeat while a delete holds its row; a dry run (`delete_none`) moves none): the silence pass holds its offline alert by the same reading (`of_silence`), until the agent has had a heartbeat interval and `GRACE_SECONDS` since the check came back, and writes one `parent_down` row a silence, which every read of the alert's last word on the agent passes over. An SSL expiry alert goes by the certificates the check's reporting agents see together (`CertificateAlertCoreService.view`): each warned of in its band, all ended once every one sees a safe one; an agent silent past the check's threshold holds nothing back, one whose check fails does (its last certificate still counting), and one that passed but read none is taken at the last it saw within that threshold. Each certificate is told of once in each band until the end is told or recorded, however its agents come and go: a warning's row records the band and the day it expires (`ssl:lte:<band>:<yyyymmdd>`, `CertificateAlertCoreService.judge`); only the one that expires soonest is resent. One renewed within its band, never safe, goes on under its warning, whose rows then name each day they stand for (`<yyyymmdd>,<yyyymmdd>`, the newest five, `AlertCRUD.rename_state`), so what became of its notifications and when it is due again are the one warning's. A row of an earlier release (the band alone) stands for any certificate in that band until its agent sees a safe one. A report queues only the results it stored itself, and a check no enabled alert evaluates queues nothing, and one whose alerts were all disabled or deleted after its results were queued has its queue dropped undecided at the next pass; the pass lists queued checks from the queue's primary key, one probe per check (`AlertDecisionCRUD.checks_with_queued`). Migration 022 starts every existing check's cursor at its newest stored result, so a result stored before the upgrade is stale and one an agent buffered during it is decided. The delivery worker (`app/background/notification_delivery_worker.py`, started in the lifespan, `NotificationDeliveryCoreService`) keeps `DELIVERY_SLOTS` attempts in flight, claiming more as slots free, in turn across providers (fewest in flight first), at most `PROVIDER_SHARE` in flight for one provider across every server process (its `sending` rows under a live lease), and a provider with nothing in flight its first due row even when every slot is held (one attempt past the slots for each such provider, up to `IDLE_PROVIDER_EXTRA` a claim), so dead providers, however many, never hold a healthy one's: it claims due rows FOR UPDATE SKIP LOCKED in a short transaction, marks them `sending` under a lease (`CLAIM_LEASE`), delivers each with no transaction open (an attempt cut off at `ATTEMPT_TIMEOUT_SECONDS`), and records sent, `retrying` (backoff `RETRY_DELAYS`, up to `MAX_ATTEMPTS`) or failed as each ends; a graceful stop hands the rows of the attempts it cuts off back, `retrying` and due at once (`NotificationLogCRUD.release_attempts`), and a row whose worker died is claimed again once its lease lapses, and a row waits while an earlier-decided row of its alert, subject and provider is undelivered, so a recovery never overtakes its outage. At its claim each row is judged alone: one whose payload cannot be read, whose provider's type this release does not know, or whose settings break the judgement fails alone, and only a database error stops the pass; one whose alert, provider or check is disabled, deleted or off the alert, or whose pair is snoozed, is suppressed, and so is the recovery of an outage that reached nobody. Whether anybody was told is one fact apart from the status, `notification_logs.reached`: true once an attempt was received by somebody or may have been (sent; an email some recipients were refused; a message or request sent whole whose endpoint never said that it refused it, never an HTTP connection dropped unanswered or an answer that is not HTTP: `BaseNotificationProvider.may_have_arrived`, read from the steps each attempt notes in its `Handover`, `app/notifications/providers/base.py`, never from the error it ended in), never taken back by a later attempt, NULL otherwise and on a row an older release sent; every rule that asks (the recovery, late telling, both rate-limit counts) reads it through `_REACHED` in `notification_log_crud.py`. The rate limit counts what reached somebody or may have, by `delivered_at` (plus the others sending under a live lease, never the row itself, nor one the limit held back), over a window of at most `MAX_RATE_LIMIT_WINDOW_MINUTES`. The silence alerts queue the same way; a provider's test send (web, admin API and MCP) is delivered directly, with no database connection held while it waits (`NotificationCoreService.test_provider` reads the provider in a session of its own, the web route authenticates in one, `EditorUserWebNoSession`, and so does every admin API request, `require_api_user`). A provider's config is read by its schema's types (`app/notifications/config_fields.py`): a save refuses a bad value by its field's name alone and stores the config typed, and a stored row's optional bad value takes its default, a required one failing the delivery; an address field holds addresses separated by commas (`app/core/mail_address.py`), a stored one keeping those mail can be sent to (a stored From address, the one found in its text, `find_address`), and every attempt at one notification has the same Message-ID (its log row's id). An update that would leave a rate limit count with no window is refused, judged on the row as updated. The web form posts each field as its text (`config_<name>`) and the view service builds the config from the schema, an unticked box as false. The agent key's bcrypt check and hashes run on a worker thread (`app/core/bcrypt_secret.py`, `*_threaded`), never on the event loop. A report refuses a result timestamped more than five minutes past the server's clock (`RESULT_CLOCK_TOLERANCE`, counted in `results_failed`). Every report carries the agent's clock as it sends it (`timestamp`, an ISO-8601 UTC string set by `_post_batch` on every POST, replays included; a number from an older agent is read as Unix seconds however large, `ReportTimestamp` in `schemas/check_result_schema.py`, and one no time can hold is a 422); its lead over the server's clock as the report arrives puts the agent in one of three states (`app/core/clock_lead.py`, where `RESULT_CLOCK_TOLERANCE` and the other lines live): OK, FAST past `CLOCK_FIXED_MARGIN` (60 s), REFUSING past `RESULT_CLOCK_TOLERANCE` (300 s), each left only past a dead band (FAST to OK at `CLOCK_CLEAR_MARGIN`, 30 s; REFUSING to FAST at `CLOCK_REFUSING_CLEAR_MARGIN`, 270 s); a slow clock is OK, and how far behind it runs is kept apart (`agents.clock_behind_seconds`, `next_clock_lag`, written by a report only when it moves more than `CLOCK_LAG_MARGIN`, 30 s, NULL when right; one recorded goes only within `CLOCK_LAG_CLEAR_MARGIN`, 15 s), so the silence alerts, a check's health and a parent's outage read its results' ages by the server's clock. The results' stamps never move the clock state: a second signal, apart, counts every result refused as stamped ahead, once each and per episode: its id (the result's own, or one derived from its check and stamp) goes into `refused_future_results` (unique per agent, ON CONFLICT DO NOTHING, `RefusedFutureResultCRUD`, purged past 24 h by `job_purge.py`), so a report sent again counts nothing, and the agent's `future_refused_count` (BIGINT default 0) grows by the ids actually added, restarting with `future_refused_since` when the last refusal (`last_future_refusal_at`) is more than 24 h old (`AgentCRUD.add_future_refusals`), in a plain update that is never skipped, run last in the report after its admission, so the report, already a locker of the row, waits only for a heartbeat holding it, never behind an operator's FOR UPDATE queued meanwhile; the card shows a red "N results lost (stamped ahead) since <first loss of the episode>" beside the dead-letter badge while the last refusal is within 24 hours (`FUTURE_REFUSAL_SHOWN_FOR`, the `future_refusal_recent` filter), whatever the clock says now, and the admin API's agent carries the three fields. A numeric report stamp, or a string that reads as a finite number, is Unix seconds. The agent row (`clock_ahead_seconds`, `clock_ahead_at`) is written only when the state changes, with the lead and the time at that moment, and the state is read back from the stored lead (`clock_state`: none OK, past 300 s REFUSING, else FAST; every change stores a lead on its own side of the lines, so no state column is needed), judged against the row the report loaded (`CheckResultCoreService._clock_lead_change`), so a steady or hovering clock, at any line, and a right one run no extra statement. The lead is rounded up (`math.ceil`), so one past 300 s by a fraction of a second, whose results the tolerance's strict `>` refuses, is stored as 301 and reads REFUSING. The agent's card shows FAST as an amber "clock N min fast" and REFUSING as a red "clock N min fast: results may be lost" (N the stored lead's `shown_minutes`, the `clock_minutes` filter, as of when it was recorded): it never says the results are refused, since REFUSING holds down to 270 s, where they are stored again, and refusal is per result, so a report's older results can be stored while its newest are refused; its tooltip says results more than 5 minutes ahead are refused and that this clock passed that line when it was recorded; the admin API's agent carries both fields. Measured fresh by each report, the state follows a corrected clock and a server clock that jumped, and the results' stamps (a replayed backlog, a late batch) never move it. A report that writes either is judged on the agent's row first (`require_still_admitted`), even with nothing to store, and the clock write comes after the inserts and skips a row another transaction holds (SKIP LOCKED, `AgentCRUD.set_clock_ahead`), so it never waits: the next report writes it. An agent with no secret cannot register again by itself. The pending budget is per address and agent, so anyone at the agent's address can spend it (an accepted same-network limit).

The agent builds every one of these from `LUXSWIRL_SERVER_URL`, the server's address with no path (`apps/agent/app/agent/server_api.py`), and refuses to start on one that carries a path, credentials or an invalid port.

### Admin API (`/api/v1/admin`)

Authenticated by a user's API token (`Authorization: Bearer lsw_...`, created in the My Account panel), which acts as that user with their role: `ApiUser` / `ApiEditor` / `ApiAdmin` in `app/api/deps.py`. A user holds at most `MAX_LIVE_TOKENS` (25) live tokens (`ApiTokenCoreService.create_token`, `ApiTokenLimitException`), since each has its own budget. Every authenticated request spends the token's one budget for the whole admin API (`rate_limit.admin_token_calls`, `security.admin_api_rate_limit`), counted in `require_api_user` before the request is marked for audit, so a refused role, scope or body counts and a 429 writes no audit row; the routes' own decorators stay for the stricter ones (password reset). A token's scopes narrow the role: the fleet's `family:action` vocabulary with wildcards, ported from LuxPM (`app/core/authorization/scopes.py`); each admin router declares its family with `dependencies=[Depends(require_scope(<family>[, admin_writes=True]))]` (read for GET/HEAD, else write, or admin on an admin-only router); a route that reaches another family adds `dependencies=[Depends(require_scopes(...))]` (jobs to checks, agent delete and keys, and bulk create's alerts through `ScopedBulkCreate`); a clone of a check with alerts to copy needs `alerts:write`, judged in core on the mappings copied (`ApiPrincipal.may_assign_alerts`, `TokenScopeException`; the web has no scopes). Tokens made in the web form are read only, read and write, or full (`ApiTokenCoreService.ACCESS_SCOPES`). Every authenticated request is audited in `audit_api_calls` (`AdminApiAuditMiddleware`, `app/api/audit_middleware.py`, marked by `require_api_user`: user, token, method, route template, status, duration, address; never the query string or body; written after the response in its own `worker_session`, a failed write only logged; `ApiAuditCoreService`, 90 days, purged in `job_purge.py`), shown with the MCP calls on the admin page Settings > API Activity (`/settings/api-activity`, `api_activity_router.py`) and each user's own in My Account (`/profile/activity`). See `docs/user-guide/admin-api.md`.

| Method | Path                         | Role | Purpose                                     |
| ------ | ---------------------------- | ---- | ------------------------------------------- |
| `GET`  | `/api/v1/admin/me`           | any  | The token's user, their role, and the token |
| `GET`  | `/api/v1/admin/openapi.json` | any  | The admin API's OpenAPI document            |

Checks (`/api/v1/admin/checks`, by id): `GET` list (the `PaginatedResponse` page envelope; filters agent_id, check_type, tag, search, enabled_only, status) and `GET /{id}` for any token, each check with `latest_status`/`latest_latency_ms`/`success_rate_24h` read as the status dashboard reads them (`current_result()` in `apps/backend/app/crud/_check_health.py`, the alerts' rule within the silence threshold: of the latest results of the agents that run the check now, a failing one if any, else the newest, a disabled check having none (unknown), and for a distribute check whose agent has none, as after a move, the newest of the rest of its pool (`Placement.stand_ins`); the agents of a check placed by a selector are read first, by `AgentAssignmentCoreService.placement`, at most three statements however many checks: the list reads it in the statement that applies the `status` filter, `CheckCRUD.list_page_with_health`, and a single check, its dependents and a write's response read it in one batch; the 24 h rates are one more batched query); `POST`, `PATCH /{id}`, `DELETE /{id}`, `POST /{id}/clone`, `/enable`, `/disable` for an editor, and for an admin alone on a synthetic check. A viewer's token sees `target`, `connection_string` and `nameserver` as their scheme, host and port alone (`core/target_origin.py`: a parser that keeps nothing a credential can sit in and shows `***` for a host it cannot read with certainty), `query` and `description` with every credential masked (`apps/shared/credential_mask.py`), and no `script_code` (`AdminCheckCoreService._response`). The web pages (the `shown_target(current_user)` filter), search (a viewer's matches only what they are shown) and bulk-made names (host and port, no path) follow the same rule; an editor or admin reads the target with credentials masked.

A DNS check's `nameserver` is an IP address, the only form an agent can ask (`apps/shared/dns_nameserver.py`): every write refuses any other (DNS over HTTPS by name) in `_check_endpoints.py`, one stored before is left alone when an edit sends it back unchanged, and a run with a stored DNS-over-HTTPS one fails at once saying so.

A MySQL check's URL takes one option, `ssl`, once and in lower case (`apps/shared/mysql_url.py`): every write refuses any other, a blank `ssl` and anything after a `#` in `_check_endpoints.py`, one stored before is left alone when an edit sends it back unchanged, and the agent fails a run with one before it connects, since TLS asked for any other way (`?SSL=true`, `?sslmode=require`) would send the login in plain text.

A check's own latency limits (`app/core/latency_limits.py`): past `latency_warn_ms` a check that is up is degraded (`current_result()`'s `slow_ms`: the slowest of the latest results of the agents that run it, null while it is down, unknown, or within its limit), which changes how it is drawn and nothing that reads up or down (uptime, outages, a parent's mute, `latest_status`); served as `degraded` and `slowest_latency_ms`. Past `latency_fail_ms` the agent fails the run (`CheckExecutor._held_to_limit`, kind `latency_limit`), for an agent that names the feature `latency-limit`. A `threshold` alert with `check_limit` in place of `value` tells of a degraded check (`threshold_for`), never while the check is down. One with a `value` is quiet about a run that failed for its latency when everyone it notifies was told of that outage already, or is about to be (`LatencyAlertCoreService.told_as_down`, read from the log's rows; the alerts that tell of outages are judged first). The public verdict with none down and some degraded is `slow` ("Degraded Performance"); `degraded` there means some are down.

An http or json check is judged by one `expected_status` or by `accepted_statuses`, a list of codes and classes (`app.shared.accepted_status`), never both. An agent names what it can do with each heartbeat (`agents.features`) and each fetch of its checks (`AGENT_FEATURES`, `app.shared.agent_protocol`); the list is refused while an agent that would run the check has not named the feature, and a check with one is never served to such an agent (`services/core/_agent_features.py`; `FEATURE_OF` in `core/agent_features.py` names each setting that needs a feature, `assertions` among them). `keep_failed_answer` has a failed http or json check send the first 4 KB of its answer (`checks/_kept_answer.py`) as `response_data`; the server stores it for no other check (`Check.kept_answer`), and shows it to editors and admins alone. A regular expression is read where it is saved, on the event loop, so one bulk create or import takes at most 50,000 assertions, whose regular expressions hold at most 500,000 characters together (`require_assertions_bounded`, `schemas/check_assertion_schema.py`), judged before any is read.

An agent that names no `ip_address` (`LUXSWIRL_IP_ADDRESS`, `app/agent/address.py`) is recorded with the one its registration and heartbeats come from (`client_address`, `api/deps.py`). A replicate or distribute check's `agent_selector` is read in one place (`app/core/check_placement.py`): a write refuses one whose `tags` or `agent_ids` (agent names) is no list of strings, and a stored one no rule reads matches no agent and is logged with its check, never failing an agent's request or the silence alerts. A create, clone or import, or a change of mode or selector, that names no agents (`require_selector`: no `agent_ids` or `tags`, an empty `agent_ids`, or `any` of no tags) is refused; a manual check's clone is made without the selector it kept. A new check tag holds no comma, as an agent's (`CheckTagList`); `remove_tags` still takes one off.

Bulk (`/api/v1/admin/checks/bulk/{enable,disable,delete,modify}`, editor, 1 to 10,000 `check_ids`, or the list's `filters` with the `expected_count` they match, refused with nothing done when another number does; a delete takes no `status` filter): enable and disable run now, while delete and modify queue a maintenance job and answer `202` with it. The whole selection is judged first (`AdminCheckCoreService.judged_selection`): an unknown id is a 422, and a synthetic check in a non-admin's selection is a 403, with nothing changed or queued. `dry_run` in any of these bodies, a bulk create's or an import's answers 200 with what the call would do to each check (`CheckDryRunCoreService`): the request's own judgement, then the code its job runs (`CheckBulkRunCoreService` for a create and a modify), inside a savepoint that is always rolled back (`DryRunCRUD.undone`), so its rows and locks are gone at once; a delete stops short of the cascade alone (`bulk_delete(dry_run=True)`), and a modify, create or import takes at most `DRY_RUN_MAX` (1,000) checks, since it is judged in the request. What a bulk job does is changed in that shared code, never in its handler alone. The bulk job handlers (`maintenance_handlers/_bulk_outcome.py`) refuse a job whose owner is no longer an active editor or admin, and keep their counts and first errors in the job's `progress`, on a failed job too (`JobFailed`, `maintenance_worker.py`); a failed job's `error` is stored without SQL or credentials (`MaintenanceJobCoreService.mark_failed`). `GET /api/v1/admin/maintenance-jobs/{id}` (any token) returns the job, and `POST /api/v1/admin/maintenance-jobs/{id}/cancel` (editor, `jobs:write`; the web's Cancel on the job's status partial and the MCP tool `cancel_maintenance_job` too) cancels it while it is queued, for its owner (an active editor or admin) or, for another user's job, an active admin whose request may act as one (`actor_is_admin`: the web's role, the token's `checks:admin`, so an admin's "Read and write" token is refused as an editor is) (`MaintenanceJobCoreService.cancel`), leaving it `failed` with the error `Cancelled before it ran` (`CANCELLED_ERROR`; v1's statuses hold it): one conditional update (`MaintenanceJobCRUD.cancel_queued`, `WHERE status = 'queued'`) that the worker's FOR UPDATE SKIP LOCKED claim either waits behind or skips, so the cancel and the claim never both win (claims themselves take turns under one advisory lock, so a second server never passes a job the first is finding unreadable); a cancel of a job already cancelled (never started) answers it again, while a running or finished job is `MaintenanceJobStartedException` (409, `JOB_STARTED`), since a running job commits its entries as it goes, and another editor is refused 403. A request never rides on another user's job: while one user's delete of an agent or status page is queued or running, another user's is refused `MaintenanceJobQueuedException` (409, `JOB_QUEUED`, naming the job in `detail.job_id`; the web says so in its toast or the delete form), the same user's repeat is their own job, and a target whose jobs keep ending as one is queued (the insert is tried once more) is `MaintenanceTargetBusyException` (409, `TARGET_BUSY`), never a 500. Dependents: `GET`/`PUT /api/v1/admin/checks/{id}/dependents` (PUT replaces the whole set, editor). Results (any token, `AdminCheckResultCoreService`): `GET /api/v1/admin/checks/{id}/results` (paged, `since`/`until` window, last 24 h by default, at most 31 days), `/results/{result_id}` (with `response_data` and artifact metadata; only through its own check), `/history` and `/summary` (`hours` 1-720, or `since` in its place; a history's buckets are sized by `core/history_window.py` and widen to fit `max_points`). A viewer reads every `error` masked (a DNS check's nameserver cut to its origin), no `response_data`, and of `metrics` only the detail panel's sections (dns, mysql, postgres, synthetic, `response.ssl_certificate`), masked; a synthetic check's `error` reads as the type of what failed alone (`Synthetic check failed: TimeoutError`) and its `synthetic` metrics as figures alone, in the web panel too (`masked_error`/`masked_metrics` in `core/target_origin.py`, `core/synthetic_result.py`). List `page` is capped at `MAX_PAGE` (`schemas/admin_page_schema.py`).

Agents (`/api/v1/admin/agents`, by id; `AdminAgentCoreService`): `GET` list and `GET /{id}` for any token; `PATCH /{id}` (the web edit form's fields; agent-reported `agent_run_id`/`ip_address`/`version` refused), `DELETE /{id}` (202, `agent_delete` job), `POST /{id}/{approve,reject,pause,resume,disable,enable,archive,restore,force-reload}`, `POST /{id}/key`, `POST /{id}/key/regenerate` (keeps the recovery secret: an active agent recovers its new key itself; either key route refuses a pending or rejected agent, 422), `DELETE /{id}/key` (voids the recovery secret too: that install registers again for approval) for an editor, with the synthetic-placement rules of `AgentCoreService`. Every status action judges the agent on its row as locked (reject, pause, disable and archive with `AgentCRUD.lock`, resume, enable and restore with `lock_without_key`, which a long write of its checks never holds up). Approve returns no key, and refuses an agent whose recovery secret a revoke voided (422; with authentication on). `GET /agents/install` (MCP `get_agent_install`) answers the agent's compose file, whose one source is `core/agent_install.py`: `docs/deployment/agent.md` shows it rendered for the example address and `VERSION`, held to it by `tests/agents/test_agent_install.py`, and it never holds a registration key. Alerts (`/api/v1/admin/alerts`; `AdminAlertCoreService`): list and get (with `notification_provider_ids`, `check_ids`) for any token; create, `PATCH`, soft `DELETE`, enable/disable, `PUT /{id}/providers` and `PUT /{id}/checks` (replace by difference, `AlertCRUD.replace_*_mappings`, kept rows keep their state and snooze) for an editor; `POST`/`DELETE /{id}/checks/{check_id}/snooze` for any token. Unknown provider or check ids are a 422, checked before any write; `trigger_config` is validated against its trigger type (`schemas/alert_trigger_config_schema.py`); attaching or detaching a synthetic check is an admin's; `is_global` is fixed at creation; a snooze ends within a day (`AlertCoreService.MAX_SNOOZE`, the web's too). Notification providers (`/api/v1/admin/notification-providers`; `AdminNotificationCoreService`): list, `/types`, get for any token, a viewer's with `config: null` and an editor's with its secrets hidden (`shown_provider_config`, `core/provider_config_mask.py`); create, `PATCH` (config replaced whole, a secret sent back hidden kept by `with_stored_secrets` unless the destination changes or certificate checks go off, `AdminNotificationCoreService._reveal`; the web form still shows and posts them), soft `DELETE`, enable/disable, `/test` for an editor. Notification logs (`/api/v1/admin/notification-logs`, any token): errors through `mask_url_paths`, targets as the token's role reads them (`shown_target`), and `message`, what the notification said: its row keeps it once delivery ended (`kept_payload`, `notification_logs.payload`), every address cut to its host since the column is not encrypted. A test send (`is_test`, in every provider's own form) carries a check's latest result when `check_id` names one, which needs `checks:read` too. Insights (`admin_insight_router.py`, `InsightCoreService`, any token whose scopes grant each family read; the MCP tools `what_happened`, `fleet_health` and `explain_alerts`): `GET /checks/outages` (each agent's runs of failures from `OutageHistoryCRUD`, put together by `core/outage_span.py`: a replicate check's agents each speak for themselves, any other check's outage goes on through a move; a notification belongs to the outage begun by the result it was decided on, and tells of one by the state its row records, `OUTAGE_NEWS`; `fleet_health` counts flapping by the same outages), `/checks/fleet-health` and `/checks/{id}/alerts`. `POST /jobs/{id}/checks` takes one `kind` or a `template` (`ScanTemplateCoreService`), whose plan is import entries that `CheckTransferCoreService.bulk_import_checks` makes and links, and `dry_run` for either (made in `DryRunCRUD.undone`, then listed; inside it every wait for a lock is a request's, `every_wait_bounded`, and one that runs out answers `CheckBusyException`, which the loops that keep each check's failure pass on, `DryRunCRUD.end_if_busy`; between two checks it gives way to a write that waits for a row it holds, `DryRunCRUD.give_way`). A rule of a template that names no `check_type` makes the port's fitting check, a dns one for port 53 as the kinds do. Whoever makes many checks (a bulk create, an import, the checks from a scan) has every host's name looked up before it takes a lock (`CheckLookupCoreService.look_up`; in a request at most `LOOKUPS_SECONDS`, 15, together, past which it is a 422 and nothing is made) and hands what was found to each check's judgement (`vetted`). Where a check connects is read in one place, from its settings alone (`core/check_reach.py`, `reach_of`; no name is looked up, and an address and a name are one machine only where a scan found them together, and never for a public address, whose holder chooses its reverse name, `HostNames`; a host is said only as `target_origin` shows it to a viewer; both answers are worked out in a thread, by lookup and never by comparing each host with each check): `GET /jobs/{id}/coverage` (`ScanCoverageCoreService`, MCP `get_scan_coverage`) lists what a completed scan found that no check running on its own agent watches, and `GET /checks/suggested-parents` (`ParentSuggestionCoreService`, MCP `suggest_check_parents`) the checks to have depend on their machine's ping check and the dependents whose parent pings another; both only read, and a suggestion is applied by the dependents call. Registration keys (`/api/v1/admin/registration-keys`, admin only; `AdminRegistrationKeyCoreService`): list, get, create (`201`, plaintext `key` once), `POST /{id}/revoke` (a revoked key is refused again with 422); `created_by`/`revoked_by` are the token's username. Status pages (`/api/v1/admin/status-pages`; `AdminStatusPageCoreService`): list (`is_public`) and get for any token; create (private by default), `PATCH`, `PUT /{id}/items` (the typed item list replaced whole; every check and agent id it names must exist) and `DELETE` (202, `status_page_delete` job) for an editor; a taken slug is a 409, the web's too (`StatusPageCoreService`). A page holds at most `MAX_ITEMS` (500) items, `MAX_GROUP_CHECKS` (1,000) checks a listed group, `MAX_PAGE_CHECKS` (10,000) named checks and `MAX_FILTER_GROUPS` (10) filter groups (`schemas/admin_status_page_schema.py`); a write past one is a 422 by any path (admin API, web editor), and a page stored past one keeps what it holds, never more (`StatusPageCoreService.require_within_caps`). A render resolves only a page's first `MAX_FILTER_GROUPS` filter groups, each cut at `MAX_GROUP_CHECKS` by its query's LIMIT and drawn with the count it leaves out, its down checks first (`DashboardRender.match_filter_groups`; the health past the cuts is read for at most `MAX_JUDGED_CHECKS` (5,000) checks a render, and counts in the verdicts; a page or group that leaves checks out says so and is `no_known_issues`, never `operational`, `overall_health`; its `tags` match a check that has, or whose agent has, ANY of them, and its `exclude_tags`, stored only when it has some, leave out one that has, or whose agent has, any; the names and targets a search reads are read once a render), so an anonymous render's statements stop growing at the cap and its checks stay under one statement's bind parameters. A page's own filter (`config["filter"]`, `PageFilter`: an agent, any of some tags) holds for every filter group besides the group's own, never for what is listed by hand; one that cannot be read, or names an agent deleted since, matches nothing (`page_filter`, `NO_AGENT`), and the web form writes it only when it differs from what the form was drawn with (`filter_drawn`). A public page's refreshed part (`status_page_public_content.html`: overall status and cards) is kept as HTML for `PUBLIC_RENDER_SECONDS` (15) per page, `updated_at` and range (`public_renders`, `app/core/render_cache.py`: 64 entries, 64 MiB, one render at a time a key); the page's row is read on every request, so an edit shows at once and a page made private is never served from it, and a private page is never kept. A write of a slug, name or description takes what the admin API takes by either path; the web form writes only the fields edited, so a page stored before a rule still saves. A check is a page's own item once (a page stored with repeats keeps them, never more), and counts once in the page's figures. Settings (`/api/v1/admin/settings`, admin only; `AdminSettingCoreService`): list (`category`), get, `PUT /{key}`, `POST /{key}/reset`, `POST /metrics-token` (201, the new token once). `SettingsCoreService.set_setting` holds a value to the setting's stored type and rules (422) and, like `reset_setting`, applies what the setting governs by either path (TimescaleDB policies for `database.*`, the display preferences in `core/display_settings.py`); `metrics.bearer_token` is generated, never set, and read masked. Each start gives a stored setting the rule, type and default of `default_settings.py` and never changes its value (`ensure_default_settings`). Database maintenance is two scheduler jobs (`DatabaseMaintenanceCoreService`): `database_maintenance`, plain VACUUM and the aggregates' refresh, its interval the setting `database.maintenance_interval_hours`, applied as it is set and at each start (`SettingsCoreService.apply_maintenance_interval`), or, while that is 0, `SERVER__DATABASE_MAINTENANCE_INTERVAL_HOURS`; the Database Health page draws both jobs' stored runs as a trend (`MaintenanceTrendCoreService`); and `full_vacuum`, off by default, which is VACUUM FULL's only path and runs only while its job is on and within `database.full_vacuum_start_hour`/`_hours`, by hand included. Scheduler (`/api/v1/admin/scheduler/jobs`, admin only; `AdminSchedulerCoreService`): list, get, `/{job_key}/history`, `POST /{job_key}/{enable,disable,run,reset}`; enable and disable set the state (`SchedulerCoreService.set_job_enabled`); an unknown key is `SchedulerJobNotFoundException` (404); a run by hand (API or web) takes the job's lease as the scheduler does, so one held is `SchedulerJobBusyException` (409); a failed run's error is recorded and answered through `MaintenanceJobCoreService.readable_error`, never the SQL statement or a credential. A run, scheduled or by hand (`SchedulerCoreService._run_leased`), commits its `running` row first, runs the job with no session open, and records its outcome, the job's counts and the lease given back in one transaction; one cut off by a stop, or whose lease lapsed, is recorded `failed` with no duration, and counts as no failure. Users (`/api/v1/admin/users`, admin only; `AdminUserCoreService`, which re-reads the actor with `UserCoreService.require_active_admin` before every change, as the web's user pages do): list, get, create (201), `PATCH`, `DELETE` (204), `POST /{id}/reset-password` (ends the user's sessions and API tokens), `POST /{id}/unlock`. The user services raise typed errors by either path: `UserNotFoundException` (404), `LastActiveAdminException` (409), a taken username `DuplicateResourceException` (409), a password off policy `ValidationException` (422); no one deletes their own account. Agent jobs (`/api/v1/admin/jobs`, by id; `AdminJobCoreService`): list (`status`, `job_type`, `agent_id`), `/types` (each type's params JSON Schema) and get for any token, a viewer's with `error`, `params` and `result` masked (`JobCoreService.read_by`, the web panel and MCP too); create (201, `created_by` the token's username), `POST /{id}/cancel` (a finished job is `JobFinishedException`, 409), `DELETE` (204) and `POST /{id}/checks` (`ScanCheckKind` ping/web/ssh/database/dns/tcp from a scan's hosts, via `JobToCheckCoreService`; `core/scan_check_names.py` names the services known by their port and the names each one's check may have, one made as plain TCP before the service was known included; a job with no scan result is a 422) for an editor. `JobCoreService.create_job` holds every job's params to its type's `params_schema` (`JOB_CLASSES`, stored as validated; an unknown key is refused) and refuses a `requires_agent` type with no agent, or an agent in `UNADMITTED_AGENT_STATUSES` (422), by either path; an agent-written result is read through `read_result` (`app/core/job_result.py`) alone, as it arrives and as stored: a value that is not its key's kind is as if not sent (`NetworkScanCoreService.scan_hosts` reads a scan's hosts by it); a dispatch assigns only rows still pending (`JobCRUD.assign_pending`); a job its agent never reports on is failed by the job purge pass (`JobCoreService.fail_overdue_jobs`: `running` past its type's `default_timeout_seconds` plus `REPORT_MARGIN`, or `assigned` past the longest with its agent working on nothing), and a result after that is ignored as for any finished job; checks made from a scan count and name a host whose own name or address is refused and make the others; an unknown job is `JobNotFoundException` (404). Bulk create (`POST /api/v1/admin/checks/bulk/create`, editor) and export/import (`/api/v1/admin/agents/{id}/checks/{export,import}`, admin) go through `CheckTransferCoreService`, the web's too: import and bulk create are maintenance jobs keyed by what they ask (`target_id` a hash of kind, owner and params), so different requests are different jobs and a repeat while one is queued is the same job (at most 10,000 checks; the admitted agent, alerts and size judged before queueing; each entry made in its own savepoint). Every writer that reads an agent's check names to choose new ones (bulk create, import, checks made from a scan) first holds them (`CheckCoreService.hold_check_names`: an advisory lock per agent, then the agent judged admitted under FOR KEY SHARE), so two writers for one agent never make a name twice, an archive in flight refuses the write, and an agent delete (which takes the same hold before judging its synthetic checks, after the server-wide bulk check writes lock `CheckCRUD.hold_bulk_check_writes`, which every agent delete, bulk delete of checks and import takes, so no two of them run at once) waits for it, and stamps the agent's `checks_updated_at` once after its last check (`mark_checks_changed`), so the agent's reports and heartbeats are answered while it writes. An export carries every setting of each check (`CheckExport`, `schemas/import_export_schema.py`), its parent by name when it is on the same agent and by id otherwise; the import links parents after every entry is made, the whole file judged on the links as they will be (`CheckTransferCoreService._link_parents`: the ones it changes taken away first, so the entries' order decides nothing), and tells of a check made or changed whose parent could not be linked in its job's `parent_not_linked`, apart from `errors` and `failure_count`, the entries not made; and `replace` changes only the settings the entry names, a null one cleared (an export writes an unset setting as null, so a replace restores it; null for what every check has is that entry's error). An export is held to no limit (`CheckExportEntry`), so a value stored before a limit existed never stops it; an import is (`CheckExport`), and over the admin API and MCP an entry with a setting outside what a check takes refuses the call by name (`CheckTransferCoreService.enqueue_import_checks`), while the web upload reports it as that entry's error. A maintenance job's `params` are encrypted at rest (`EncryptedJSON`), since an import's entries wait there with their secrets. A job whose outcome could not be written (the database gone as it ended) is failed by the worker's next pass, as one left running by a restart is (`mark_interrupted_on_restart`). Every maintenance job handler re-judges its owner when it runs (`maintenance_handlers/_job_owner.py`): an active editor or admin, an active admin for an import; bulk delete, modify, enable/disable and agent delete act on a synthetic check only when the queueing request's `actor_is_admin` (the web's role, the token's `checks:admin`), stored in the job's params by `MaintenanceJobCoreService.enqueue`, is true and the owner is still an active admin (`acts_as_admin`; a job without it spares every synthetic check), and an agent delete queued again with a different `actor_is_admin` while one is in flight is a 409; errors kept in a job's `progress` pass `MaintenanceJobCoreService.readable_error`.

### MCP server (`/mcp`)

The AI-agent surface, ported from LuxWX's `app/mcp/` (itself LuxPM's): Streamable HTTP (stateless, JSON responses), mounted in `app/main.py` with its session manager in the lifespan. `MCPAuthMiddleware` (`app/mcp/server.py`) authenticates the user's `lsw_` API token (`Authorization: Bearer` or `X-API-Key`) through `ApiTokenCoreService.authenticate`, counts failed tokens per client (`rate_limit.credential_attempts`, as every limit by address counts one: an IPv6 address by its /48 and an IPv4-mapped one as its IPv4, `rate_limit_client`, while the audit and the agent's record keep the whole address; each lookup holds room in the count until it is answered, and a request that finds the room held waits for it, so wrong tokens sent at once pass no more than those sent in turn and right ones sent at once are let through, unless the database keeps one waiting `CREDENTIAL_WAIT_SECONDS`; a token let through since the process started, `mcp_known_tokens`, holds no room and is not stopped by a spent count, so wrong tokens from an address never hold up the right ones in use there, and is looked up at every call all the same, one call at a time, forgotten and counted once refused; 50 are kept for each user) and each token's calls (`rate_limit.mcp_token_calls`, the admin API's budget), and holds no session across the request: authentication commits `last_used_at` in its own short transaction, before the body is read and again once it is in, so a token revoked, or a user demoted or disabled, while a client holds the body back never acts with its old rights, each tool call runs in its own (`worker_session`), committed before its result is sent, and the audit row in another; POST only (GET and DELETE are 405), served at `/mcp` and `/mcp/`; a body over `MCP_MAX_BODY` (1 MiB) is 413 and a token past `MCP_TOKEN_IN_FLIGHT` (4) requests in flight is 429, both before the transport, a request counted from before its body is read until it is answered (`in_flight`); a call cancelled before its audit row is written (a stop) writes it shielded, arguments counted, as failed when the call had not answered yet (`MCPAuditCoreService.log_interrupted_call`); the SDK's input validation is off so the gate runs first on every call; an argument the tool's input schema does not name is then refused by name, once for every tool (`_refuse_unknown_arguments`), before its handler runs, so a schema names every argument its handler reads. Every tool is in `app/mcp/authorization/registry.py` with the scopes and role its admin route needs; an unregistered tool is denied, and `list_tools` shows a token only what it may call. Tools (`app/mcp/tools/`) wrap the admin core services with the caller's role; they cover the admin API whole (the owner's ruling, 2026-12-22; `tests/mcp_server/test_mcp_covers_the_admin_api.py` maps every operation to its tool), one module a family; `docs/user-guide/mcp.md` lists them. A tool that deletes something, ends access or replaces a secret carries `DESTRUCTIVE` (`tools/_base.py`), a hint that has the client ask its person, never the gate. `body_schema` builds every input schema with its references inlined; an update takes its fields in `changes` (`tools/_changes.py`), refused when it is left out; a tool that returns checks takes `fields`. Prompts (`app/mcp/prompts.py`, text that names the tools to call and reads nothing) and resources (`app/mcp/resources.py`: `luxswirl://fleet-health`, `luxswirl://checks/{check_id}`, `luxswirl://status-pages/{status_page_id}`, each its tool's own handler and so its masking) go through the same `_answered` as a tool call: gated by every tool they stand on (`PROMPT_TOOLS`, `RESOURCE_TOOLS` in the registry; one with no entry is denied, and the lists show a token only what it may use), within the token's budget, audited as `prompt:<name>` and `resource:<name>`, a refusal a JSON-RPC error. The lists name kinds alone, never a stored check or page. A scope only some of a tool's calls need is judged by `require_tool_scope` (an alert named in a bulk create or modify needs `alerts:write`, as `ScopedBulkCreate` and `ScopedBulkModify` ask on the routes). Every call is audited in `audit_mcp_tool_calls` (`MCPAuditCoreService`, arguments masked with their keys and cut to 4 KiB a string and 128 KiB a row as stored, nothing a caller pads a call with hiding what it acted on (`core/audit_row_budget.py`): a longer row is kept in the fullest of a few fixed forms that fits, each cutting every value of the row by the same limits, so no value takes another's room: repeats go first, at every depth, then long texts, then lists inside entries, until an entry keeps only the start of what names it (`_NAMING`); every list not shown whole gives its count and a digest of all of it, or is covered by the digest of the list around it, made of the masked list alone; in a thread, 90 days; a provider's config is kept by its fields known to hold no secret, `core/provider_config_mask.py`, a check's address (target, connection string, nameserver, a bulk item's URL) by its scheme, host and port, any other URL by its scheme and host, a setting's value only for a plain setting, and LuxSwirl's own keys are hidden by prefix wherever they sit); a failed call is rolled back before its audit row. Admins read every user's calls on Settings > API Activity (filters window, tool, user, token, outcome; a call's masked arguments in its detail panel), and each user their own tokens' calls in My Account (`ApiActivityViewService`, ported from LuxWX's MCP usage pages). See `docs/user-guide/mcp.md`.

### Infrastructure

- `GET /metrics` - Prometheus exposition (optional bearer token from Settings > Registration Keys)
- `GET /health` - Server health check (status, version, commit)
- `GET /health/ready` - Readiness: 200 while the database answers a ping, 503 otherwise (the container healthcheck)
- `GET /api` - API information
- `GET /docs`, `GET /redoc` - OpenAPI documentation (outside production)

### Prometheus Metrics

The `/metrics` endpoint exposes:

- `luxswirl_check_success` - Whether check succeeded (1/0)
- `luxswirl_check_up` - Whether check is still reporting (1/0)
- `luxswirl_check_degraded` - Whether the last run passed slower than the check's own `latency_warn_ms` (1/0; no series without that limit), each agent's own
- `luxswirl_check_latency_seconds` - Check latency in seconds
- `luxswirl_check_last_execution_time` - Timestamp of last execution
- `luxswirl_agent_up` - Whether agent is reporting (1/0)
- `luxswirl_agent_subprocesses`, `luxswirl_agent_open_file_descriptors`, `luxswirl_agent_file_descriptor_limit`, `luxswirl_agent_container_processes`, `luxswirl_agent_container_process_limit` - What the agent and its container hold, as its last heartbeat said (the container's two are not stored: after a server restart they are back with the next heartbeat); a count of children over `FAR_OVER` (`core/agent_processes.py`) is said on the card and in `fleet_health`
- `luxswirl_agent_stored_reports`, `luxswirl_agent_dead_letters` - Batches on the agent's disk, waiting or refused for good, as its row holds them

All metrics include labels: `agent`, `check`, `type`, `target` (the target's scheme, host and port alone, `core/target_origin.py`). An agent's `luxswirl_agent_checks_{executed,succeeded,failed}_total` are the running totals its heartbeats carry, set and never summed, so they restart with the agent. A series belongs to the agent and the check that wrote it: each scrape drops every series of an agent archived, deleted or renamed (whoever has its name now), and of a check deleted, renamed, retyped or no longer run by that agent (`MetricsCollectorCoreService.refresh_agent_status`; for one placed by selector, by `AgentAssignmentCoreService.placement`, five statements a scrape at most). `luxswirl_check_http_status_code` holds the last run's code alone, and a figure that is no number is skipped.

### OpenTelemetry

Off until `OTEL_EXPORTER_OTLP_ENDPOINT` names a collector (OTLP over HTTP; `docs/user-guide/opentelemetry.md`). Each app carries the emitted `app/core/telemetry.py` (`luxarch --emit telemetry`, never hand-edited), set up in its entry point with the instrumentors, which are installed only while it exports.

- **What may leave** is one list, `apps/shared/tracing.py` (`exported_attributes`, the `redact=` of both): each attribute by name, held to a shape. A new span attribute is exported only once it is listed there. No target, header, body, script, answer or error text is; a statement goes without its values; `exception_text="withhold"`. The tests send to a collector of their own and search every byte for planted values (`apps/backend/tests/telemetry/`, `apps/agent/tests/test_agent_process_traces.py`).
- **One trace from a check's run to its notification.** The agent's run is a trace (`CheckExecutor.run_check`); its place (`traceparent`) goes in the result, onto the agent's disk too. The server keeps it beside the row each worker takes, `alert_decision_queue.traceparent` and `notification_logs.traceparent` (a column default, so every path that writes a row keeps it), and `following` (`app/core/tracing.py`) goes on with it: in the same trace, since a decision has one result and a delivery one decision. A report holds many runs, so it is a trace of its own, linked. An agent that sends no traces has its story begin with the report.
- **Whose trace a request joins:** an agent's, on `/api/v1/agent/` alone (`IncomingTraceContext`); a stranger's `traceparent` is not read, and `tracestate` and `baggage` never are. The server names no trace in what it sends. The agent instruments its clients to the server one by one (`traced`), never a check's.
- **A statement is a step** (`StatementsInATrace`): outside a trace it is not recorded, or each poll of a worker would be a trace.
- **Metrics** are the Prometheus registry turned into OTLP as it is sent (`app/core/otlp_metrics.py`, `app/background/metrics_export_worker.py`): add a figure to `MetricsCollectorCoreService` and both have it. The agent sends none: its figures ride its heartbeats.
- **A collector that is no help** costs nothing (`apps/shared/otlp.py`): the exporters send from threads no stop waits for, read the start of an answer, and the log says once an hour that it is down.
- **Settings:** OpenTelemetry raises on many a value it cannot use, some as it is imported, with tracing off too. `apps/shared/otel_settings.py` (`settle`, called by each `app/__init__.py`) leaves it only those in `_READ`, which are read as the export is set up, where a refusal is an ERROR and costs the export alone. One an operator needs besides those is added there and to the settings reference.

## Security

### Agent-Server Communication

**HTTPS Enforcement:** External servers MUST use HTTPS to protect credentials in transit. Agent credentials are transmitted in the `Authorization` header and must be encrypted.

**Allowed without HTTPS (internal/local networks):**

- Same Docker network: `http://server:9000`, `http://luxswirl_server:9000`
- Localhost: `http://localhost:9000`, `http://127.0.0.1:9000`
- Private networks (RFC 1918): `http://192.168.1.x:9000`, `http://10.x.x.x:9000`, `http://172.16-31.x.x:9000`
- Local domains: `http://hostname.local:9000`

**Requires HTTPS (external/public):**

- External hostnames: `https://server.example.com:9000`
- Public IPs: `https://1.2.3.4:9000`

**Testing override (UNSAFE - never use in production):**

```bash
# ONLY for testing/development
LUXSWIRL_ALLOW_INSECURE_HTTP=true LUXSWIRL_SERVER_URL=http://test.example.com:9000 python -m app.main
```

**Implementation:**

- URL validation in `shared/url_security.py`
- Automatic validation during agent startup and registration
- Clear error messages with fix instructions

### Credential Protection

**Log Scrubbing:** Every log line passes through the redactor `shared/log_redaction.py:scrub`, which both services hand to the fleet logging module (`configure_logging(redact=...)`, `app/core/logging_config.py`). It scrubs the message, the traceback and every `extra=` field:

- Database connection strings (passwords masked: `mysql://user:***@host`)
- Bearer tokens (`Bearer ***`)
- API keys (`api_key=***`)
- Every credential LuxSwirl issues, by its prefix (`apps/shared/own_credential.py`, the one list its makers, the redactor, the MCP audit and `mask_credentials` read). A metrics token and an API token share their prefix with ordinary names (`luxswirl_metrics_daily`), so they are told by shape: whole always, cut short from the first 16 characters (hex for the one, with a capital among them for the other)
- Password fields in JSON (`"password":"***"`)
- Values a database error quotes: PostgreSQL's DETAIL (`Key (col)=(***)`, `Failing row contains (***)`), asyncpg's refused argument and a codec's `invalid UUID '***'`

A failed database statement carries its SQL but never its bound values: every engine is created with `hide_parameters=True` (`app/db/database.py`, `alembic/env.py`), and the error handler answers a 500 that says nothing of the error, so the log line and the 500 hold no key hash, connection string or script a write bound.

A failed notification is logged once, by `NotificationCoreService` (`deliver`, `test_provider`), as a warning carrying the error it stores and shows to every signed-in user, never a traceback. That error (`_delivery_error`) is built from typed fields alone, never an error's text, which quotes what was sent or received (the request URL, whose path can be the endpoint's credential, a header value, an SMTP AUTH line a server echoed): the HTTP status with its standard phrase, the exception's type and its root cause's, an SMTP reply code, an OS error's `strerror`, the SSRF refusal's own text, and a webhook header refusal's (`core/http_header.py`, naming a valid header name, never a value). A webhook's `additional_headers` are held to what HTTP can send (an RFC 7230 token name, a printable-ASCII value) when the provider is saved and again before its client opens. The providers raise without logging.

**Credential Storage (Encrypted at Rest):**

Agent credentials (`agent_id`, `api_key`, `recovery_secret`) are encrypted using **Fernet encryption (AES-128-CBC + HMAC)** and stored at `/app/data/agent_credentials.json`. The checks cache (`/app/reports/checks_cache.json`, which holds the checks' targets and connection strings) is encrypted under the same key.

**How it works:**

1. **Registration:** Agent registers with server using `LUXSWIRL_AUTH_KEY` (registration key)
1. **Approval:** Server generates unique agent-specific API key; the agent fetches it with the registration key plus the per-agent recovery secret it was given at registration
1. **Storage:** Agent encrypts and saves credentials to persistent Docker volume, atomically (a temporary file, fsync, then rename), so a failed save leaves the old file whole
1. **Restart:** Agent loads and decrypts credentials with the install's key

**Encryption details** (`apps/agent/app/agent/install_key.py`):

- **Algorithm:** Fernet (AES-128 in CBC mode + HMAC for authentication)
- **Key:** random, generated once per install (`Fernet.generate_key`) and stored at `/app/data/agent_encryption.key`, mode 0600, beside the credentials file (the directory the credentials file really sits in, a symlink followed). A key in place is read with no lock (it only ever appears whole, by rename). Only a start that finds no key takes an exclusive `flock` on `.agent_encryption.key.lock` in the data directory: under it, it reads again and, if there is still no key, writes one to a temporary file (0600), flushes it, renames it onto the key path, flushes the directory, then removes the temporary files of killed starts. A key another process made is never replaced, a concurrent start waits and uses it, and a kill leaves only a temporary file. Where a key must be made, a filesystem without `flock` stops the agent with an error naming the data directory, and a lock file it cannot open with one naming the lock file, its owner and mode. A key file readable by others is set back to 0600 with a warning (if that fails, a warning and it is still used)
- **Never replaced:** a key file that cannot be read or holds no valid key, a key that cannot be created (the data directory must be writable), and credentials that do not decrypt under the key, stop the agent at start with an error naming the key file (`EncryptionKeyError`, raised by `load()` and `save()`; `main` exits 1), whether or not credentials exist yet. A missing key is generated only when nothing on disk needs it: credentials that no key opens are never re-registered over. A credentials file `load()` cannot use (unreadable, no `agent_id`) still makes or reads the key before `load()` returns, registration lets `EncryptionKeyError` through, and `main` exits 1 when `run()` cannot continue
- **Files from before the install had a key:** a credentials file or checks cache encrypted under the old key derived from hostname + machine-id (PBKDF2-HMAC-SHA256, `legacy_key`, kept only for this) is read with it once and written again under the install's key; no agent re-registers. A checks cache that no key opens is dropped and fetched from the server
- **File format:** Binary blob (not JSON-parseable), 0600
- **Migration:** Existing plaintext credentials files are encrypted on first load

**Docker usage:**

```yaml
# An agent of its own on another host: docs/deployment/agent.md
services:
  agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:<version>
    volumes:
      - agent_data:/app/data  # Credentials and their key persist here
    environment:
      LUXSWIRL_SERVER_URL: https://server.example.com:9000

volumes:
  agent_data:  # Persistent volume - survives container restarts
```

**Important notes:**

- The key does not depend on the hostname or machine-id: a container rebuilt, renamed or moved to another host with its data volume keeps its credentials
- Back up the data volume whole: the credentials file and `agent_encryption.key` are useless apart
- **Disable encryption:** Set `LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION=true` (testing only - logs warning): the credentials file is written as plaintext JSON; the checks cache stays encrypted under the install's key

**Security properties:**

- ✅ A copied credentials file or checks cache cannot be decrypted without the install's key
- ✅ No two installs share a key, so one install cannot read another's files
- ✅ The checks cache, on the reports volume, is protected by a key that is not on that volume
- ✅ Automatic migration from plaintext and from the old derived key
- ⚠️ The key sits on the data volume beside the credentials: it protects a copied file, not a copied volume
- ⚠️ Does not protect against attacker with container shell access

**Troubleshooting:**

*The agent exits: the key file cannot be read, holds no valid key, or the credentials do not decrypt under it:*

```bash
# Restore /app/data/agent_encryption.key from the backup the credentials came from, or start over:
docker compose stop luxswirl_agent
docker compose run --rm --no-deps --entrypoint rm luxswirl_agent -f /app/data/agent_credentials.json /app/data/agent_encryption.key
docker compose up -d luxswirl_agent
# Agent registers again; approve it in the server UI
```

*Inspect encrypted credentials (debugging):*

```bash
# View encrypted file (binary)
docker exec luxswirl_agent cat /app/data/agent_credentials.json
# Output: gAAAAABpEjRErHp5IaxG... (Fernet-encrypted binary)

# Temporarily disable encryption for debugging (NOT for production)
docker compose run --rm -e LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION=true luxswirl_agent
```

**Future enhancements:**

- v1.1: OS keyring support (Linux: libsecret, macOS: Keychain, Windows: DPAPI)
- v1.1: Credential vault integration (HashiCorp Vault, AWS Secrets Manager)
- v2.0: KMS integration for cloud deployments

### Check Configuration Security

**Database credentials:** Database check types (MySQL, PostgreSQL) require connection strings with passwords. Best practices:

- Use read-only database users for monitoring queries
- Restrict query permissions (SELECT only)
- Consider credential vault integration for production (planned v1.1)
- Connection strings are scrubbed from logs automatically
- A MySQL URL's `?ssl=true` asks for verified TLS (`apps/agent/app/checks/mysql.py`): a server whose handshake offers none is refused before the login is sent
- SSRF (`apps/shared/ssrf.py`): every IPv6 form carrying an IPv4 address is judged as that address; a PostgreSQL unix socket counts as private; a database driver dials an address the checks' own lookup vetted, its name kept for TLS (`apps/agent/app/checks/_vetted_driver.py`: asyncpg is given a loop, aiomysql an address); the agent's http transport judges each address again as it dials it; an address naming over `MAX_TARGET_HOSTS` (16) hosts is refused, and so is a URL whose host cannot be read (`UnreadableUrlError`), whatever the settings; saving a check or provider resolves in a thread. Webhook and Home Assistant providers post through `app/notifications/providers/_vetted_http.py` (metadata always refused, private networks per the setting), the email provider through `_vetted_mail.py` (the client is given a socket open on a vetted address and keeps the name for TLS), and the bulk preview never probes a non-public address and is limited per session (`BULK_PREVIEW_RATE_LIMIT`)

**Synthetic checks:** Execute arbitrary Python code via `exec()`. Security notes:

- AST validation in `core/synthetic_security.py` blocks dangerous operations
- **Use only in trusted environments** (self-hosted, controlled scripts)
- Timeout enforcement (60 seconds default)
- **Do not allow untrusted users to create synthetic checks**
- Consider isolated container execution for production (planned v2.0)

### Security Audit

A v1.0 security audit assessed risk as MODERATE → LOW after fixes, with positive findings on secure subprocess execution, SQL injection prevention, and input validation.

## Database Architecture

### Schema

See `docs/architecture/database.md` and `docs/architecture/overview.md` for detailed documentation.

**Models** (`apps/backend/app/models/`):

- `agent.py` - Agent model with relationships and computed properties
- `check.py` - Check model with agent relationship
- `check_result.py` - CheckResult model (TimescaleDB hypertable)
- `base.py` - Base classes and mixins (TimestampMixin, SoftDeleteMixin, etc.)

**Key features:**

- SQLAlchemy 2.0 with `Mapped` and `mapped_column`
- Async throughout with AsyncSession
- TimescaleDB hypertable partitioned by timestamp (1-day chunks)
- Continuous aggregates `check_results_5min`, `check_results_hourly` and `check_results_daily` (`init_timescale`, materialized only). No refresh of the hourly or daily one ever covers a span whose raw results retention may have dropped (a refresh deletes such buckets): the maintenance cycle and both TimescaleDB refresh policies start where the results are whole (`AggregateRefreshCoreService`: the retention in force, every earlier one as recorded in the unlisted settings row `database.results_dropped_before`, the oldest chunk), fitted at start (`SettingsCoreService.apply_retention_settings`), at each cycle and at each change of `database.retention_days`, whose new policy first runs `REFRESH_MARGIN` (6 h) later. The hourly aggregates are kept at least 90 days (the setting's minimum; a lower value stored earlier stays, with its policy held at 90 at start), and hours it lacks while their results are there are read raw and rebuilt (`rebuild_hourly_gaps`, at start and each cycle). The artifacts' retention policy follows `database.artifacts_retention_days`. `check_artifacts` takes a failed run's recordings alone; those of each check's newest passing run are in the plain table `latest_pass_artifacts`, where a newer run's take their place (`ArtifactCoreService._keep`: the server's rule, whatever release the agent is, under an advisory lock only uploads take), and a run whose result is not stored yet waits there undecided (`run_passed` NULL) until the check's next upload The results' policy is never moved by a start: a `database.retention_days` still at 90 beside another policy (an older release's `SERVER__DEFAULT_RETENTION_DAYS`) takes the policy's days (`SettingsCoreService._show_results_kept`). Uptime windows (status pages' 24 h / 7 d / 30 d / 90 d, the dashboard's and admin API's 24 h rates) are counted by `CheckResultCRUD.get_uptime_counts_bulk`: whole hours from `check_results_hourly` up to two hours ago, the edges from raw results, so a 90-day window does not scan raw results
- Automatic 90-day retention policy (configurable)
- Soft delete (alerts, notification providers) is the emitted asset `app/db/soft_delete.py`: the session hides deleted rows from every ORM read, relationship loads included; a read that must see them says `execution_options(include_deleted=True)` (the notification log, a delivery claim)
- Optimized indexes for common query patterns
- Relationships with lazy loading strategies

### Services Layer

Located in `apps/backend/app/services/core/` (business logic) and `apps/backend/app/services/views/` (template context assembly):

- **AgentService** (`agent_service.py`) - Agent CRUD, stats, online status
- **CheckService** (`check_service.py`) - Check CRUD, upsert patterns
- **CheckResultService** (`check_result_service.py`) - Results processing, history, analytics, summaries
- **MetricsService** (`metrics_service.py`) - Prometheus metrics generation

All services use SQLAlchemy 2.0 async API with asyncpg driver.

### Configuration

Set database connection via environment variables (Pydantic Settings):

```bash
export DATABASE__HOST=localhost
export DATABASE__PORT=5432
export DATABASE__NAME=luxswirl
export DATABASE__USER=luxswirl
export DATABASE__PASSWORD=luxswirl
export DATABASE__ECHO=false  # SQL query logging
```

Or use nested delimiter syntax:

```bash
export DATABASE__URL=postgresql+asyncpg://luxswirl:luxswirl@localhost:5432/luxswirl
```

## Code Style Notes

- **Async/await**: All I/O operations are async throughout the codebase
- **Type hints**: Used extensively with `typing` module and modern Python 3.10+ syntax (`str | None`)
- **Naming conventions** (enforced by `make arch`):
  - Models: `app/models/{name}_model.py`
  - Schemas: `app/schemas/{name}_schema.py`
  - CRUD: `app/crud/{name}_crud.py`
  - Core service: `app/services/core/{name}_core_service.py`
  - View service: `app/services/views/{name}_view_service.py`
  - JSON router: `app/api/v1/routers/{name}_router.py`
  - Web router: `app/web/routers/{name}_router.py`
  - Files prefixed with `_` are shared helpers (exempt from naming rule, use only when genuinely multi-consumer)
- **Imports**: `app.`-prefixed within each component (`from app.models.foo import ...`) — `apps/backend/app/` and `apps/agent/app/` are both the `app` package. Shared code is `app.shared.*` (the `apps/shared` SSOT overlaid on each leg's placeholder package). Imports go at the top of the file, enforced by `make arch` (`fw.no_inline_imports`, `shared.no_inline_imports`) — use `TYPE_CHECKING` for circular deps.
- **Docstrings**: Google style format with Args, Returns, Raises sections
- **Logging**: Structured logging via `app.shared.logger.get_logger()`
- **Error handling**:
  - Custom exceptions in `core/exceptions.py`
  - Exception handlers in `apps/backend/app/main.py`
  - Proper HTTP status codes (200, 201, 204, 404, 409, 422, 500)
- **SQLAlchemy 2.0**:
  - Use `Mapped` and `mapped_column` types
  - Async sessions with `AsyncSession`
  - `select()` for queries, not legacy Query API
- **Pydantic**:
  - BaseModel for schemas with `model_config = ConfigDict(...)`
  - Settings for configuration with `SettingsConfigDict`
  - Field validators with `@field_validator`
- **FastAPI**:
  - Dependency injection with `Depends()`
  - Router registration with `APIRouter`
  - Response models with `response_model`
  - Proper status codes with `status_code` parameter
- **Architecture** (see `docs/architecture/backend.md` for the full chain):
  - Web router → view service → core service → crud → models
  - JSON router → core service → crud → models
  - Routers do HTTP plumbing only — zero business logic, zero raw SQL, zero view-context assembly
  - View services build template context (pagination math, multi-service aggregation)
  - Core services own business logic and transactions; never touch raw SQL
  - CRUD modules are the only place that runs `db.execute(...)`, `select()`, `update()`, `delete()`, `text()`
  - View services do not import each other (helpers prefixed with `_` are exempt)
  - Enforced by `make arch` (luxarch guard) + `pyproject.toml [tool.importlinter]` (import-graph contracts)

## Recent Improvements (2024-10-22)

### Web UI - Check Detail Panel

The check detail panel has been enhanced with Uptime Kuma-style visual design:

**30-Minute Status Bar:**

- Visual timeline showing the last 30 minutes of check health
- Each bar represents one minute of aggregated check data
- Gradient styling:
  - Success: `bg-gradient-to-t from-green-600 to-emerald-400` with glow
  - Failure: `bg-gradient-to-t from-red-600 to-rose-400` with glow
  - No data: `bg-gradient-to-t from-dark-bg-tertiary to-slate-700`
- Hover effects with `scale-105` and enhanced shadows
- Tooltips showing per-minute details (count, avg latency, status)
- Implementation: `CheckDetailService` groups results by minute using `defaultdict`

**Time Range Selector:**

- Default: 4 hours of history
- Options: 4h, 8h, 24h, 3d, 7d
- HTMX-driven updates on selection change
- Dynamic labels throughout UI reflecting selected range

**Layout Structure:** Following Uptime Kuma's proven design pattern:

1. Header with status badge and time selector
1. Check metadata (name, target, type, interval)
1. Current status with pulsing indicator dot
1. 30-minute visual status bar
1. 2×2 statistics grid (current response, avg response, uptime %, total checks)
1. Performance chart (Chart.js with latency over time)
1. Recent events accordion (collapsed by default)

### Web UI - Status Dashboard Stability

**Fixed: Check Ordering Inconsistency**

- **Problem**: Checks appeared in different order on each HTMX refresh
- **Root cause**: Query sorted by `check_name` only, causing unstable sort for duplicate names across agents
- **Solution**: Changed to `ORDER BY agent_id, check_name` for deterministic ordering
- **File**: `apps/backend/app/services/views/status_view_service.py:153`

**Fixed: Checks Randomly Disappearing**

- **Problem**: Checks like "check_web" would appear/disappear on refresh
- **Root cause**: Query only looked at results from last 5 minutes (`cutoff_recent`)
  - Checks with intervals > 5 minutes would have no recent results
  - Status filter would then exclude them as "unknown"
- **Solution**: Removed time window on latest results query
  - Now gets most recent result regardless of age
  - Checks always appear with their last known status
- **Files**:
  - `apps/backend/app/services/views/status_view_service.py:117` (removed `cutoff_recent`)
  - `apps/backend/app/services/views/status_view_service.py:177` (removed timestamp filter)

**Technical Details:**

- Uses window functions (`row_number() OVER (PARTITION BY check_id ORDER BY timestamp DESC)`)
- Batch queries minimize database round-trips
- Stable sort ensures consistent UI presentation
- Status shown even if check hasn't run recently

### Web UI - Visual Enhancements

- Pulsing status indicator dots (`animate-pulse`)
- Gradient backgrounds with inner shadows
- Smooth transitions on hover (`duration-200`)
- Professional dark mode optimized for monitoring
- Responsive design with Tailwind utility classes

See `CHANGELOG.md` for complete change history.

## Recent Improvements (2025-11-07/08)

### Check Type Metrics Enhancement

All database and DNS check types now use the standardized `metrics` parameter for storing check-specific data:

**Pattern:**

```python
return self.create_result(
    success=success,
    latency_ms=total_latency_ms,
    error=error,
    metrics={
        "check_type": {
            # Check-specific metrics here
        }
    }
)
```

**DNS Checks** (`checks/dns.py`):

- Stores: TTL, authoritative flag, recursion flags, record count, records, canonical name
- UI displays DNS Query Details section with blue gradient theme
- Shows nameserver, record type, flags, and all returned records

**MySQL Checks** (`checks/mysql.py`):

- Stores: connection_latency_ms, query_latency_ms, row_count, columns, error_type
- UI displays MySQL Query Details section with orange/yellow gradient
- Shows performance breakdown and query metadata

**PostgreSQL Checks** (`checks/postgres.py`):

- Stores: connection_latency_ms, query_latency_ms, row_count, columns, error_type
- UI displays PostgreSQL Query Details section with indigo/blue gradient
- Shows performance breakdown and query metadata

**UI Template** (`templates/web/partials/panels/checks/check_detail_panel.html`):

- Lines 202-289: DNS section
- Lines 291-357: MySQL section
- Lines 359-425: PostgreSQL section
- All sections follow consistent design pattern with gradient themes and performance grids

### Example Check: Self-Monitoring

Created PostgreSQL check for monitoring LuxSwirl's own database:

```sql
-- Check: luxswirl_database_health
-- Target: postgresql://luxswirl:luxswirl@timescaledb:5432/luxswirl
-- Query: SELECT COUNT(*) as total_results FROM check_results
-- Interval: 60 seconds
-- Purpose: Dogfooding - monitor LuxSwirl with LuxSwirl
```

### Architecture Notes

**Metrics Storage:**

- Check results store type-specific data in `metrics` JSONB column
- Template accesses via `latest.additional_data.{check_type}`: `latest` is the newest bucket of the panel's history (`CheckDetailViewService`), each card's section completed with its defaults (`PANEL_SECTION_DEFAULTS`)
- Services map database JSONB to Pydantic schemas for validation
- UI renders metrics in themed sections matching check type

**Registry Pattern:** Both checks and notification providers use registry pattern:

- `agent.register_check_type()` for check types
- `NotificationRegistry.register()` for notification providers
- Enables easy extensibility without modifying core code
