# LUXSWIRL-651: MCP does everything the admin API does

- **Look at the tokens your AI agents hold.** The same token can do far more after the upgrade: a **Read and write** token creates, changes and deletes checks, alerts, providers, status pages and agents; an admin's **Full** token manages users, settings and keys too. My Account, API Tokens: make a narrower one where that is too much, and revoke the old one.
- **Restart AI clients after the upgrade**, so they list the new tools.
- **MCP's `list_jobs` answers with a summary of each job**; `include_result: true` or `get_job` has the result, which lists each host once with its `categories`. The admin API's list is as it was, and takes `include_result=false`.
- **A scanned host counts in every category it has a port open in**, so a scan's category figures can add up to more than its hosts. The web panel recounts scans already stored.
- **A 401 on the admin API and MCP says whether a token was sent.** A script that compares the text needs the new one.
- **A bulk change that assigns an alert needs a token that grants `alerts:write`**, on the admin API and MCP, as a bulk create does.
- **A status page's group sorted by status lists failing checks first**, as its editor says; it listed them last.
