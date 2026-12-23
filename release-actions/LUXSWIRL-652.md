# LUXSWIRL-652: agents understand several accepted status codes

- **Upgrade every agent with this release.** An agent of this release can judge an HTTP or JSON check by several status codes (`200` or `401`, or any `2xx`). No check can ask for that yet: the server offers it only for checks whose agents understand it.
- **Network discovery tells Docker's networks by their interface**, so a LAN inside `172.16.0.0/12` is suggested, and Docker's own networks are not, whatever their range. It runs on the agent.
