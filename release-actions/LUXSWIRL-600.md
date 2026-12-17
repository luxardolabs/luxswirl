# LUXSWIRL-600: a failed result names its kind, and a viewer reads the kind

- **Migration 029** adds `check_results.error_kind` (nullable). Run the migration before starting the new server, as every upgrade does (`docker compose --env-file .env.prod run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head`); `make prod-deploy` runs it. Results stored before it have no kind and read as before.
- **Viewers read a label, not the error text.** A viewer's admin API token, MCP and the check panel now show a failed result's kind ("Connection refused", "Unexpected HTTP status") in place of the masked error, once the agent that ran it is on this release. Editors and admins read the error whole, as before.
- **Admin API, additive:** each result carries a new `error_kind` (`connection_refused`, `http_status`, `dns_nxdomain`, ...; the set grows, so read an unknown value as a failure of no known kind). `error_type`, null on every result before, now carries the failure's category (`timeout_error`, `connection_error`, `database_error`, `query_error`, `authentication_error`, `unknown_error`).
- **Webhook and Home Assistant notifications:** `error_type` in the payload now carries the same category where it was null.
- **Agents:** a check that succeeds on a retry no longer reports the failed attempt's error on its successful result.
