# LUXSWIRL-654: errors, logs and images after the guard update

- **A database error answers `"error": "INTERNAL_ERROR"`** on the API, as every unexpected 500 does; it was `DATABASE_ERROR`. A client that compares the code needs the new one.
- **Log lines name an error by its type** (`error_type`), its text in the traceback. A log search on the `error` field of a failed job, a scheduler run or the agent's config needs changing.
- **nginx's two configuration files are required**: a front whose `nginx/nginx.conf` or `nginx/proxy.conf.template` is missing refuses to start, where it started on an empty directory.
- **The first username on `/setup` needs at least 3 characters**, as on the Users page.
- **Upgrade the agents**: the 2026.12.1 agent image carries 15 fixable HIGH and CRITICAL vulnerabilities in the Node that Playwright ships; this one carries none. The image is about 110 MB larger, and synthetic checks run on Chromium 161, where they ran on 153.
