Notifications: `agent_name` (webhook, Home Assistant) and `{{AGENT}}` (email, custom messages) now carry the agent's name, as every page shows it, where they carried its hostname. Tell webhook and Home Assistant users: an automation that matches the hostname matches the name instead. An agent with no name still shows its hostname. Restart AI clients after the upgrade: `get_check_results` takes `success`.

A viewer reads every web address in a stored check error cut to its host.
