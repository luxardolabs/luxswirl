# Agent Credential Encryption

## Overview

LuxSwirl agents encrypt their API credentials at rest using **Fernet encryption** (AES-128-CBC + HMAC). This protects credentials stored in `/app/data/agent_credentials.json`, and the checks cache in `/app/reports/checks_cache.json` (which holds the checks' targets and connection strings), from anyone who obtains a copy of either file.

## How It Works

### The install's encryption key

Each install generates its own random key once, on first use, with `Fernet.generate_key()` (the operating system's random source), and keeps it in the data directory:

```
/app/data/agent_encryption.key   (mode 0600, owner read/write only)
```

- **One per install:** two agents never share a key, whatever their hostname or image, so one install cannot read another's files.
- **Read without a lock, made once under one:** a start that finds the key reads it with no lock: the key file only ever appears whole, by rename. Only a start that finds no key takes an exclusive lock on `.agent_encryption.key.lock` in the data directory (`flock`), reads again, and, if there is still no key, writes a new one to a temporary file (0600 from the start), flushes it, renames it onto `agent_encryption.key` and flushes the directory; then, still under the lock, it removes the temporary files killed starts left (every maker holds the lock while it has one, so none it finds is in use). A key another process made is never replaced, a second process starting at once waits and uses the first one's key, and a process killed while making the key leaves only its temporary file, never a partial key.
- **Making the key needs file locks and a lock file the agent can open:** where no key exists yet, a filesystem that refuses `flock` (some network filesystems) stops the agent with an error naming the data directory, and a lock file it cannot open (one an earlier run as root left) with an error naming the lock file, its owner and mode. A key already in place needs neither.
- **Kept owner-only:** a key file found readable by others (a restore by `cp -r` without `-p`) is set back to 0600 with a warning; one that cannot be changed is still used, with a warning.
- **The data directory must be writable:** an agent that cannot create its key file (a read-only directory, a full disk) stops at start with an error naming the file. It never runs with credentials it could not save, which would register a new agent at every restart.
- **Never replaced:** a key file that is there but cannot be read, or does not hold a valid key, stops the agent with an error naming the file, whether or not credentials exist yet. A new key would orphan every file encrypted under the old one.
- **Used for both files:** the credentials file and the checks cache. The cache sits on the reports volume; its key does not.

**What it protects and what it does not.** The key sits on the data volume beside the credentials file. A copy of the credentials file alone (a log bundle, a misplaced backup of one file) cannot be decrypted; a copy of the whole data volume carries the key with it and can. The checks cache lives on the reports volume, which does not hold the key, so a copy of the reports volume alone does not reveal the checks' connection strings. Protect the data volume as you would the credentials themselves.

### Registration Flow

1. **First Run:** Agent registers with server using `LUXSWIRL_AUTH_KEY` (registration key)
1. **Registered:** Server returns the new `agent_id` and a per-agent `recovery_secret`, once. The server keeps only the secret's SHA-256 digest.
1. **Pending:** Until it holds its own key, the agent authenticates each heartbeat with its recovery secret (header `X-Agent-Recovery-Secret`); the server compares it in constant time, and a wrong one counts against that agent's registration budget. Once it holds its own key the agent sends the secret only after the server refuses that key: while the server accepts the key, the secret never leaves the agent.
1. **Approved:** After an admin approves the agent, the agent fetches its `api_key` from `POST /api/v1/agent/{agent_id}/recover-key`, presenting the registration key **and** its recovery secret (header `X-Agent-Recovery-Secret`). The registration key alone, which every install shares, never issues a key for an agent.
1. **Key regenerated:** A regenerate rotates the key and keeps the recovery secret. The agent's next heartbeat, its old key alone, gets the server's 401 marked `X-LuxSwirl-Refused: agent-key` (a token in the agent-key format costs none of the pending budget). From then on the heartbeat carries the secret too, and the server answers it with `agent_key_accepted: false`. The agent recovers a fresh key as an approved agent does and stops sending the secret once the server accepts it, under the same back-off (a refused recovery is not asked again until restart; a 429 waits out its `Retry-After`, or a minute when it names none; a recovery soon after the last waits from a minute, doubling up to an hour, since another copy of the agent is likely taking the key, unless the server says that an operator made the key it replaces, `replaced_shown_key`). It does not stamp its Docker liveness file while its key is refused. The credentials file keeps the old key until the fresh one is saved over it; a fresh key the disk refuses is used, and saved at each heartbeat until the save succeeds. A 401 or 403 the server did not mark (a proxy's, a gateway's) changes nothing; likewise only the server's refusal of the registration key at `recover-key` (marked `registration-key`) stops recovery until restart, and an unmarked refusal there is asked again a minute later. The registration key is kept apart from the agent's own key for this, so `LUXSWIRL_AUTH_KEY` must stay an active registration key.
1. **Key revoked:** A revoke clears the key **and** the recovery secret's digest, so that install can never recover a key, and neither can anyone holding a copy of its credentials or a captured heartbeat. The agent's heartbeat with the secret then gets a 401 the server marks as refusing the secret (header `X-LuxSwirl-Refused: recovery-secret`, `app.shared.agent_protocol`); the agent asks `recover-key` once, is refused there with the same mark, and registers again with the registration key as a new pending agent, which an admin must approve. Only the marked refusal counts: a gateway's or another service's 401, JSON or not, never makes the agent register again. Once core has locked the agent's row, a heartbeat is judged again against what its credential was checked against: a key changed since (a revoke or regenerate during the check) is answered as refused, an agent disabled, paused or archived since is refused 403, and a recovery secret a revoke voided since is refused as void. Every other request on the agent's key (a report, a job's start or results, an artifact, the check list) is judged again the same way before it writes or answers, on the agent's row read FOR KEY SHARE (`AgentCoreService.require_still_admitted`): a key changed since is refused 401, an agent no longer active 403. A revoke, a regenerate, a pause, a disable and an archive each lock the row, so none can land between that read and the request's commit. An agent with no secret (registered before secrets existed) logs that its key is lost only on the marked refusal; it cannot register again by itself. Its new credentials replace the old ones only once the server has taken that registration; one it takes but the agent cannot save is used from memory and saved at each heartbeat until the save succeeds, never registered twice. A registration that fails (no active registration key) keeps them and is tried again at the first heartbeat five minutes later, whatever the server answers that heartbeat (past the pending budget it answers 429). A revoke and a key recovery lock the agent's row, so a recovery in flight finishes first and the revoke clears its key too. A first key generated for the agent afterwards (`POST /api/v1/admin/agents/{id}/key`, the web **Generate**) cannot reach that install, and the web panel says so.
1. **Marked refusals:** every 401 and 403 the server sends on an agent-protocol route carries `X-LuxSwirl-Refused` (`agent-key`, `recovery-secret`, `registration-key`, else `refused`): each agent router declares `route_class=AgentProtocolRoute` (`app/core/agent_refusals.py`), which marks whatever its routes and their dependencies refuse, and `tests/api/test_agent_refusals_marked.py` holds every `/api/v1/agent` route to it. A heartbeat's key sent alone is refused as `agent-key` when it is in the agent-key format, and from any agent not pending or rejected, a revoked one included (a revoke clears the key hash); any other token is refused as `registration-key` from a pending or rejected agent with no key; the agent, holding a key, reads either as its key refused. The same-origin guard's 403 to a cross-site browser request answers before any route runs, so `AgentRefusalMarkMiddleware` (same module, added just outside the guard) marks it `refused` on every agent-protocol path, as it would any other unmarked 401 or 403 the app answers there (`tests/api/test_agent_cross_site_refusal_marked.py`). The agent reads a 401 or 403 without the mark as temporary, never as the server's word on its credentials, so it needs a server that marks: run the server from the same release as the agent, or a later one.
1. **Same-network limit:** the pending budget is kept per client address and agent. Anyone at the agent's own address who knows its id can spend it with refused credentials, and the agent, its key regenerated, is then answered 429 until the hour passes instead of recovering. This is accepted for agents on a shared network; keep agents whose address others share on their own network.
1. **Encryption:** Agent encrypts credentials (`agent_id`, `api_key`, `recovery_secret`) under the install's key
1. **Storage:** Encrypted blob saved to `/app/data/agent_credentials.json` (binary format). Each save writes a temporary file beside it (mode 0600), flushes it to disk and renames it over the old one, so a save that fails part way, on a full disk say, leaves the old file whole. A symlinked path is written through to its target. Where no rename can replace the file (it is a single-file mount) it is rewritten in place instead, with a warning, and a failed write there can still damage it. The directory the credentials file sits in must still be writable by the agent: the install's key file is created there, and an agent that cannot create it stops at start with an error naming it, rather than run with credentials it could not save. With a single-file credentials mount, that directory must be persistent too, or the key is lost when the container is recreated and the agent stops at its next start
1. **Subsequent Runs:** Agent loads and decrypts credentials automatically

### Files written before the install had a key

Agents of earlier releases encrypted both files under a key derived with PBKDF2-HMAC-SHA256 from the hostname and machine-id, which every default install shares. On its first start an agent that finds such a file decrypts it with that derived key and writes it again under the install's key, generating the key first when there is none. Nothing re-registers. The derivation is kept only to read those files.

### File Format

**Encrypted File:**

```
Binary Fernet token (not JSON-parseable)
File permissions: 0600 (owner read/write only)
```

**Legacy Plaintext (v0.x):**

```json
{
  "agent_id": "uuid-here",
  "api_key": "secret-key-here",
  "recovery_secret": "luxswirl_rs_..."
}
```

*Automatically migrated to encrypted format on first load*

## Security Properties

### What This Protects Against

- **A copied credentials file or checks cache:** without the install's key file, neither decrypts.
- **Another install:** every install has its own key, so one agent cannot read another's files.
- **Log leaks:** credentials are scrubbed from logs.

### What This Does NOT Protect Against

- **A copy of the whole data volume:** the key file is on it, beside the credentials.
- **Container shell or host root access:** the key file and the decrypted credentials in memory are both readable.
- **Memory dumps:** decrypted credentials exist in RAM.

### Threat Model

**Design Goals:**

- Protect credentials and check definitions at rest from a copied file
- No install can read another's files
- Zero-configuration encryption (the key is generated, never configured)

**Out of Scope:**

- Protection against root/privileged attackers
- Protection against memory forensics
- Enterprise HSM/KMS integration (see Future Enhancements)

## Troubleshooting

### Error: "The agent's encryption key file /app/data/agent_encryption.key cannot be read" / "does not hold a valid key"

The key file is damaged or unreadable. The agent stops rather than generating a new key over files it could no longer read.

1. **Restore the key file** from the data volume's backup, then restart the agent.

1. **If there is no backup**, start the install over: delete the key file and the credentials file, restart, and approve the agent's new registration in the server UI.

   ```bash
   docker compose stop luxswirl_agent
   docker compose run --rm --no-deps --entrypoint rm luxswirl_agent -f /app/data/agent_credentials.json /app/data/agent_encryption.key
   docker compose up -d luxswirl_agent
   ```

### Error: "The credentials file ... cannot be decrypted with the agent's encryption key file"

The credentials were encrypted under a key this install no longer holds: the key file was lost or replaced (a data volume restored only in part), or the file came from another install. The agent stops rather than registering again over them.

1. **Restore the key file** that was beside these credentials, from the same backup, then restart the agent.

1. **Otherwise delete the credentials file**, restart, and approve the new registration:

   ```bash
   docker exec luxswirl_agent rm /app/data/agent_credentials.json
   docker compose restart luxswirl_agent
   ```

### Error: "No key file at /app/data/agent_encryption.key, and the credentials file ... does not decrypt"

The install has no key file, and the credentials do not open under the key earlier releases derived from the hostname and machine-id. The cause is one of: the agent was upgraded from such a release and its hostname has changed since (start it once with the hostname it had); the key file was lost (put it back from the data volume's backup); or the credentials file came from another install. Otherwise delete the credentials file, restart, and approve the new registration.

A checks cache that cannot be decrypted is not an error: the agent logs a warning and fetches its checks from the server.

### Inspecting Encrypted Credentials

**View file (binary):**

```bash
docker exec luxswirl_agent cat /app/data/agent_credentials.json
# Output: gAAAAABpEjRErHp5IaxG... (Fernet-encrypted binary)
```

**Temporarily disable encryption (TESTING ONLY):**

```yaml
environment:
  LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION: "true"
```

⚠️ **Warning:** Credentials are stored as plaintext JSON, and the agent logs a warning on startup. The checks cache stays encrypted under the install's key.

### Migration from v0.x (Plaintext)

**Automatic Migration:**

- First load of plaintext file automatically encrypts it
- Original plaintext file is overwritten with encrypted version
- No manual intervention required

**Rollback to an earlier release:**

- Not supported: an earlier agent cannot read files encrypted under the install's key
- Delete the credentials file and re-register if downgrading

## Configuration Options

### Environment Variables

```yaml
# Disable encryption (testing only - logs warning)
LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION: "true"

# Allow insecure HTTP (testing only)
LUXSWIRL_ALLOW_INSECURE_HTTP: "true"
```

### Docker Compose Example (Production)

```yaml

services:
  agent:
    image: ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
    container_name: luxswirl_agent_prod
    restart: unless-stopped

    environment:
      LUXSWIRL_SERVER_URL: "https://server.example.com:9000"
      LUXSWIRL_AUTH_KEY: "your-registration-key"

    volumes:
      - agent_data:/app/data  # Credentials and their encryption key
      - /var/run/docker.sock:/var/run/docker.sock:ro  # For Docker checks (optional)

volumes:
  agent_data:
    driver: local
```

## Can Credentials Be Copied to Another Machine?

**A credentials file alone: no.** It decrypts only under the install's key, which is not in the file.

**The whole data volume: yes.** The key travels with it, so a volume moved to a new host keeps the agent's identity. That is the way to move an agent; it also means a copy of the volume is a copy of the credentials. To move an agent without its volume:

1. Deploy the agent on the new machine
1. Let it register (it generates a new key and new credentials)
1. Approve the new agent in the server UI
1. Optionally: copy check configurations to the new agent

## Future Enhancements

Possible future work:

- **OS Keyring Integration:** Linux libsecret, macOS Keychain, Windows DPAPI
- **Credential Vault Support:** HashiCorp Vault, AWS Secrets Manager
- **External Encryption Keys:** User-provided encryption key via environment variable
- **KMS Integration:** Cloud KMS for enterprise deployments

## FAQ

**Q: Do I need to back up the credentials file?** A: Back up the data volume whole: the credentials file and `agent_encryption.key` together. One without the other cannot be used. If both are lost, delete what is left and the agent registers again; approve it in the server UI.

**Q: Can I use the same credentials file for multiple agents?** A: No. Each agent has its own credentials and its own key; a copied credentials file does not decrypt on another install.

**Q: What happens if I change my Docker hostname?** A: Nothing. The key does not depend on the hostname or machine-id.

**Q: Is this encryption FIPS-compliant?** A: No. Fernet uses AES-128-CBC which is not FIPS 140-2 validated. For compliance requirements, use external KMS.

**Q: Can I inspect the decrypted credentials?** A: Yes, temporarily disable encryption with `LUXSWIRL_DISABLE_CREDENTIAL_ENCRYPTION=true` (testing only).

**Q: What algorithm is used?** A: Fernet (AES-128 in CBC mode + HMAC-SHA256 for authentication), under a random 256-bit Fernet key generated once per install.

## Related Documentation

- [Agent Docker Deployment](../deployment/agent.md)
- [Security Policy](../../SECURITY.md)
- [Troubleshooting](../guides/troubleshooting.md)

## Support

For issues with credential encryption:

1. Check logs: `docker logs luxswirl_agent`
1. Verify `/app/data/agent_encryption.key` exists beside the credentials file, mode 0600
1. Test with encryption disabled (temporarily)
1. Report issues: https://github.com/luxardolabs/luxswirl/issues
