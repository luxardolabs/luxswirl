# LUXSWIRL-662: alerts that leave a tag out, hidden provider secrets, and the agent's address

- **The admin API and MCP show a notification provider's secrets as `***`**, to editors too: passwords, usernames, request headers, and a webhook URL past its host. A script that reads them back finds them hidden. Sent back in a change, a hidden value keeps the stored one; a change of host, port, security or URL, or one that turns certificate checks off, needs every secret in full (`422`). The web form still shows them.
- **Restart AI clients after the upgrade**, so they read the new tool descriptions. Change any password an assistant has already been shown, where its transcript is kept.
- **An agent's IP address is filled in** at its next heartbeat, with the address its requests come from.
- **Going back to an earlier release:** take `exclude_tags` out of every alert first. An earlier release cannot read filters that hold it, and the alert covers every check.
