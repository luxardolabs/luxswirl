Prod's agent runs on its host's network from this release on (profile `standalone-agent`), so its settings change with this deploy, never before it: with an earlier `compose.yml` they clash. In `.env.prod`, in the deploying checkout:

```
COMPOSE_PROFILES=proxy,standalone-agent
BUNDLED_AGENT=0
LUXSWIRL_SERVER_URL=https://<the address people open>
```

Without `BUNDLED_AGENT=0` or `LUXSWIRL_SERVER_URL`, `make prod-deploy` refuses before anything is sent (`compose cannot resolve the stack`). It does not miss `COMPOSE_PROFILES`, which the node's `./setup.sh` then asks for. With them, the deploy stops and removes the bundled agent's container (`luxswirl_agent`) and then starts `luxswirl_agent_host` on the same data: nothing is done on the node by hand. Afterwards `docker ps` there shows `luxswirl_agent_host` and no `luxswirl_agent`, and the Agents page shows the same agent, online.

To roll back to an earlier release, first put the three lines back as they were, and on the node, right before the deploy: `docker stop luxswirl_agent_host && docker rm luxswirl_agent_host`. The earlier `compose.yml` does not stop it, so without this two agents run on one data directory. That release's agent runs on Docker's network again, so the checks of services that let in the LAN alone fail until `luxswirl_agent` in the node's `compose.yml` is edited by hand as it was before this release (`network_mode: host`, no `networks:` and no `hostname`, `LUXSWIRL_SERVER_URL` the address people open), then `docker compose --profile proxy up -d`.
