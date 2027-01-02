# Changelog

Per-version **technical** change logs live in [`apps/backend/app/change_logs/`](apps/backend/app/change_logs/) — one file per version, e.g. `change_logs/2026.11.0.md`. This file is a pointer, not the content.

For the user-facing view of a release, see [RELEASE_NOTES.md](RELEASE_NOTES.md).

- Format and conventions: [`change_logs/writing-guide.md`](apps/backend/app/change_logs/writing-guide.md)
- Versions are CalVer `YYYY.0M.MICRO`, sourced from the root `VERSION` file.

## Versions

- [2027.01.3](apps/backend/app/change_logs/2027.01.3.md) — heartbeats with schedules, runs, groups and a host to depend on, a report by mail, an agent that watches the server, no false offline alert after a restart, and a third less CPU for the server
- [2027.01.2](apps/backend/app/change_logs/2027.01.2.md) — the database moves from PostgreSQL 16 to 18 with all it holds, memory limits on every container, verified TLS to a database on another machine, and no alert held up by a backup
- [2027.01.1](apps/backend/app/change_logs/2027.01.1.md) — an Outages page, uptime reports and failures that keep a schedule, an agent's own alert while its server is down, one notification for one outage, and a server that is no longer its database's superuser
- [2027.01.0](apps/backend/app/change_logs/2027.01.0.md) — certificates of JSON checks, checks that name themselves, a history of each agent's runs, the database's slowest statements, and a filter for a whole status page
- [2026.12.7](apps/backend/app/change_logs/2026.12.7.md) — stored secrets, request headers, shared browser scripts, a degraded state, alerts about LuxSwirl itself, and traces and metrics by OpenTelemetry
- [2026.12.6](apps/backend/app/change_logs/2026.12.6.md) — an agent that clears its dead browser processes, dependency chains, page and JSON assertions, a try before a check is saved, and maintenance windows
- [2026.12.5](apps/backend/app/change_logs/2026.12.5.md) — heartbeats for jobs that must call in, email subjects that say what happened, and one fixed address the server trusts about a client's
- [2026.12.4](apps/backend/app/change_logs/2026.12.4.md) — AI assistants answer what happened, how everything is and why an alert would tell; job cancel and delete, changes by filter, and a log of what each notification said
- [2026.12.3](apps/backend/app/change_logs/2026.12.3.md) — notification secrets hidden from the API and AI assistants, alerts that leave a tag out, and richer Home Assistant messages
- [2026.12.2](apps/backend/app/change_logs/2026.12.2.md) — AI assistants manage everything over MCP, global alerts cover every check, and a third whole-platform security audit
- [2026.12.1](apps/backend/app/change_logs/2026.12.1.md) — one-command install, upgrade, backup and restore
- [2026.12.0](apps/backend/app/change_logs/2026.12.0.md) — alerts decided in the background, agent identity and liveness, and a whole-platform security audit
- [2026.11.0](apps/backend/app/change_logs/2026.11.0.md) — admin API, AI-assistant access (MCP), and a security hardening pass
- [1.0.21](apps/backend/app/change_logs/1.0.21.md) — initial public release (legacy SemVer)
