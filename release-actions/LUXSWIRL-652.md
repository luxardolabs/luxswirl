# LUXSWIRL-652: a check can pass on several status codes, and network discovery tells Docker's networks apart

- **Upgrade the server and every agent together.** An HTTP or JSON check can now pass on several statuses (`200, 401`, or any `2xx`). A check run by an agent of an earlier release is refused the list, and the message names the agents to update.
- **Run migration 031** (`setup.sh` does it): it adds one empty column to the agents table.
- **Going back to an earlier release:** give every check with several statuses one expected status first. An earlier release does not read the list, and judges the check by 200.
- **Network discovery tells Docker's networks by their interface**, so a LAN inside `172.16.0.0/12` is suggested, and Docker's own networks are not, whatever their range. It runs on the agent.
- **A replicate or distribute check must name its agents.** One sent with no `agent_selector` is refused with a `422`; it was stored, and ran nowhere. A script that makes one sends the selector with it.
