# LUXSWIRL-641: upgrade every agent together with the server

- **Breaking, every agent:** every answer the server sends, the agent protocol included, is now the envelope `{"data": ...}`. An agent from 2026.11.0 cannot read it: it fetches its checks with a 200, runs none, and reports no error, and its heartbeat still succeeds. An agent from this release cannot read a 2026.11.0 server either.
- **Upgrade order:** upgrade the server and every agent in the same window. Pull the agent image for this release (`ghcr.io/luxardolabs/luxswirl-agent:<version>`) on every agent host and run `docker compose up -d luxswirl_agent` there. Each agent keeps its credentials and needs no re-registration.
- **Check:** each agent's card on the Agents page shows its checks again within one check-sync interval, and its results resume.
