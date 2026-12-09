# LUXSWIRL-524: each agent install encrypts under its own random key

- **No action needed on upgrade.** On its first start, an agent generates its own encryption key, `/app/data/agent_encryption.key` (mode 0600), and writes its credentials file and checks cache again under it. Files from earlier releases, encrypted under the key every default install shared (derived from the hostname and machine-id), are read with that key once. No agent re-registers. Keep the agent's hostname as it was until it has started once on the new release.
- **Back up the key file with the data volume.** The credentials file cannot be decrypted without `agent_encryption.key`. Back up and restore `/app/data` whole: a credentials file restored without its key stops the agent with an error naming the key file.
- **A damaged key file, or credentials the key does not open, stops the agent** rather than registering it again. Restore the key file from backup, or delete `agent_credentials.json` and `agent_encryption.key` and approve the new registration.
- **What it protects:** a copied credentials file or checks cache. A copy of the whole data volume carries the key: protect the volume as you would the credentials.
- **The agent's data directory must be writable by the agent** (it is, in the shipped compose): the key file is created there, and an agent that cannot create it stops at start with an error naming it.
- **Downgrading the agent is not supported.** An older agent cannot read files encrypted under the install's key: it registers again as a new pending agent.
