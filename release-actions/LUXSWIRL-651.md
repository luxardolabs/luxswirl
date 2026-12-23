# LUXSWIRL-651: MCP does everything the admin API does

- **Look at the tokens your AI agents hold.** The same token can do far more after the upgrade: a **Read and write** token creates, changes and deletes checks, alerts, providers, status pages and agents; an admin's **Full** token manages users, settings and keys too. My Account, API Tokens: make a narrower one where that is too much, and revoke the old one.
- **Restart AI clients after the upgrade**, so they list the new tools.
- **`list_jobs` answers with a summary of each job**; `get_job` has the result.
- **A bulk change that assigns an alert needs a token that grants `alerts:write`**, on the admin API and MCP, as a bulk create does.
- **A status page's group sorted by status lists failing checks first**, as its editor says; it listed them last.
