# LuxSwirl Documentation

Documentation for the LuxSwirl monitoring platform, organized by who's reading it.

## I just want to get it running

- **[Quickstart](quickstart/quickstart.md)** — Docker Compose to first check
- **[Installation](deployment/installation.md)** — Production install with options for compose, manual, reverse proxy, TLS

## I'm using LuxSwirl day-to-day

The user guide covers every UI feature, one document per area:

- [Dashboard](user-guide/dashboard.md)
- [Agents](user-guide/agents.md)
- [Checks](user-guide/checks.md)
- [Heartbeats](user-guide/heartbeats.md)
- [Emergency Alerts](user-guide/emergency-alerts.md)
- [Outages](user-guide/outages.md)
- [Maintenance windows](user-guide/maintenance.md)
- [Reports](user-guide/reports.md)
- [Secrets](user-guide/secrets.md)
- [Jobs](user-guide/jobs.md)
- [Status Pages](user-guide/status-pages.md)
- [Alerts](user-guide/alerts.md)
- [Alerting](user-guide/alerting.md) — would anybody be told, and alerts about LuxSwirl itself
- [Notifications](user-guide/notifications.md)
- [Settings](user-guide/settings.md)
- [OpenTelemetry](user-guide/opentelemetry.md)
- [Database Health](user-guide/database-health.md)
- [Import/Export](user-guide/import-export.md)
- [FAQ](user-guide/faq.md)

## I'm operating it in production

- **[Agent Docker deployment](deployment/agent.md)** — running agents in different networks
- **[Add a second site](guides/second-site.md)** — an agent, its checks, status pages and alerts for another place
- **[Server Docker deployment](deployment/server.md)** — server container patterns
- **[Compose layering (dev/prod/agent)](guides/deployment.md)** — overlay strategy
- **[Nginx + SSL](guides/nginx-ssl.md)** — TLS termination
- **[Database reset](guides/database-reset.md)** — when you need a clean slate
- **[Troubleshooting](guides/troubleshooting.md)** — common issues
- **[Synthetic checks guide](guides/synthetic-checks-guide.md)** + **[FAQ](guides/synthetic-checks-faq.md)** — Playwright checks (admin only)

## I'm reading the code or contributing

- **[Backend layering rules](architecture/backend.md)** — the canonical layering chain (router → service → CRUD → models)
- **[Architecture overview](architecture/overview.md)** — system-level view
- **[Agent architecture](architecture/agent-architecture.md)** — how agents are assigned to checks
- **[Database schema](architecture/database.md)** — schema, hypertables, retention
- **[Check model schema](architecture/check-model-schema.md)** — check table columns
- **[Design system](architecture/design-system.md)** — UI conventions
- **[Templates organization](architecture/templates.md)** — Jinja2 file layout
- **[Internals FAQ](architecture/internals.md)** — for maintainers
- **[Credential encryption](architecture/security-credentials.md)** — Fernet at-rest encryption details

## Reference

- **[Examples](reference/examples.md)** — copy-paste configurations
- **[Settings reference](reference/settings-reference.md)** — config keys, types, defaults
- **[Limitations](reference/limitations.md)** — what the platform does and doesn't do today
- **[Licensing](reference/licensing.md)** — AGPLv3 explained

## Repo-root files

- [README.md](../README.md) — project overview
- [CHANGELOG.md](../CHANGELOG.md) — release history
- [CONTRIBUTING.md](../CONTRIBUTING.md) — how to contribute
- [SECURITY.md](../SECURITY.md) — security policy
- [LICENSE](../LICENSE) — AGPLv3

The agent protocol is documented by FastAPI at `/docs` (Swagger UI) and `/redoc` on a running server outside production.
