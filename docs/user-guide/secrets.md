# Secrets

A secret is a credential kept once, in **Settings → Secrets**, that checks refer to by name. A check holds `{{secret:name}}` in its place, so the value is in no form, export or API answer, and a new value takes one edit however many checks use it.

**Access:** admins make and change secrets. Editors see their names, addresses and use over the API and MCP, and refer to the ones an admin opened to them. Viewers see none of it.

______________________________________________________________________

## The usual case: a Bearer token for an API

Home Assistant answers at `https://ha.example.com`, and the agent `edge` watches it. It takes two steps, as an admin, on the web or over MCP.

**1. Keep the token.** Settings → Secrets → **New Secret**, or `create_secret`:

```json
{
  "name": "home-assistant",
  "secret_value": "<the long-lived token>",
  "origins": ["https://ha.example.com"],
  "agent_ids": ["<edge's id, from list_agents>"],
  "allow_scripts": true
}
```

- `origins` is the scheme, host and port of the check's target, and nothing after it: `http://10.0.0.5:8123` for a site without TLS.
- `allow_scripts` (**Allow on agents that run synthetic checks**) is needed only when `edge` also runs a synthetic check. Without it the secret is refused for that agent, and the refusal says so. With it, any script on that agent could read the token. To keep the token from scripts, leave it off and run the check on an agent that has no synthetic check.

A token typed over MCP stays in that conversation. Typed on the web, it does not.

**2. Name it in the check's header.** The check form's **Headers**, or `create_check` and `update_check`:

```json
{
  "agent_id": "<edge's id>",
  "display_name": "Home Assistant API",
  "check_type": "json",
  "target": "https://ha.example.com/api/",
  "headers": {"Authorization": "Bearer {{secret:home-assistant}}"},
  "json_path": "message",
  "expected_value": "API running."
}
```

A refusal says what to change. The usual ones:

| It says                                         | Do this                                                                                                                                                |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| The agent runs synthetic checks                 | Turn on `allow_scripts`, or choose another agent                                                                                                       |
| The secret may not be sent to an address        | Add that address to `origins`, with the value again                                                                                                    |
| An agent reaching its server over plain http    | Give the agent an `https://` server address. On a network of your own, set `LUXSWIRL_ALLOW_SECRETS_OVER_HTTP=true` on the agent. Restart it either way |
| Sent only over TLS that proves who answers      | Leave **Verify SSL** on. For a self-signed certificate, turn on `allow_unverified_tls` for the secret, with the value again                            |
| An agent of an earlier release takes no secrets | Update the agent                                                                                                                                       |

## Making one

| Field                                         | Notes                                                                                                                                                              |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Name**                                      | Letters, digits, `_`, `.` and `-`. It cannot change, since checks refer to it                                                                                      |
| **Value**                                     | 8 to 4,096 characters, with no line break and no space at either end. It is never shown again, to anyone                                                           |
| **Addresses it may be sent to**               | A scheme, a host and a port: `postgresql://db.example.com`, `https://ha.example.com`. No path, user or wildcard. The port can be left out when it is the usual one |
| **Agents it may be given to**                 | The agents that run the checks. No other agent is sent the value, whatever checks it runs                                                                          |
| **Editors may use it**                        | Off unless ticked. See [What an editor can do](#what-an-editor-can-do)                                                                                             |
| **Allow unverified TLS**                      | Off unless ticked. Needed for a database without TLS, or one whose certificate the agent cannot verify                                                             |
| **Allow on agents that run synthetic checks** | Off unless ticked. See [Scripts](#scripts)                                                                                                                         |

## Using one

In a header or the body of an HTTP or JSON check, write it where the value goes:

```
Authorization: Bearer {{secret:home-assistant}}
```

- The secret goes only to the target's address, so that address is one of the secret's: `https://ha.example.com`, or `http://10.0.0.5:8123` for a site without TLS, where the value crosses the network in plain text. With **Connect to**, the address dialled is one of them too.
- With **Verify SSL** off, the secret needs **Allow unverified TLS**.
- For a certificate of your own CA, keep **Verify SSL** on and have the agent trust the CA, by [`SSL_CERT_FILE`](../guides/nginx-ssl.md).
- A redirect to another address is not followed.
- A value used in a header holds printable ASCII alone.

In a MySQL or PostgreSQL check, write the secret as the password of the connection string:

```
postgresql://monitor:{{secret:orders-db}}@db.example.com:5432/orders
mysql://monitor:{{secret:orders-db}}@db.example.com/orders
```

- The secret is the whole password, and the password is the only place it can be. One host, and no option but `sslmode` and `application_name` (PostgreSQL) or `ssl` (MySQL).
- The password is typed into the secret as it is: a `/`, `@` or `%` in it needs no encoding.
- The login is sent only over TLS with the server's certificate verified, whether or not the string asks for it. With **Allow unverified TLS** on, the string's own option decides.
- `certificate verify failed` means that the agent does not trust the CA that issued the database's certificate: name that CA in [`SSL_CERT_FILE`](../guides/nginx-ssl.md) on the agent.

Saving refuses a check that would send a secret to an address it does not name, or that would run on an agent it is not given to or whose synthetic checks could read it, and says what to change.

Trying a check before it is saved is held to the same rules, and so is running a saved one now.

## When a check cannot have it

The check runs and fails, and its error says why. A secret is withheld when:

- the secret no longer names the check's address or its agent;
- the agent was given its first synthetic check since, and the secret does not allow that;
- a person was shown the agent's key (**Generate** or **Regenerate** on the Agents page). Whoever has that key can ask for what the agent is given. The agent replaces a regenerated key by itself at its next heartbeat; one whose key was revoked registers again and is approved as a new agent;
- an editor set how the check uses it, and an admin has closed it to editors since. An admin opens the check, reads it and saves it. A check an admin makes, or clones from an editor's, counts as the admin's.

An agent of an earlier release takes no secrets, and a check that needs one is refused for it. So is an agent whose server address is plain `http://` to another machine: the value would cross the network readable. Give the agent an `https://` address, or, on a network of your own, set `LUXSWIRL_ALLOW_SECRETS_OVER_HTTP=true` on the agent. The bundled agent needs neither.

## Changing, replacing and deleting

- **A new value** is used from each agent's next heartbeat. An agent that is offline keeps the old one until it is back.
- **A new address**, unverified TLS or scripts needs the value typed again, so that a slip cannot send it somewhere new.
- **Deleting** one that checks refer to is refused.
- **If a value may have leaked**, change it where it was issued. Changing it here alone ends nothing.

An export holds the reference, never the value. An import needs a secret of that name to be there already, or that entry fails.

## What an editor can do

With **Editors may use it** off, only an admin sets how a check uses the secret: its target, headers, body, connection string and query, and what it keeps or asserts of the answer. An editor can still rename, schedule, tag, pause and delete that check.

With it on, an editor can do at those addresses whatever the credential allows, and read what a check reports of it. An address that repeats what it is sent, in a template, a search or a stored field, can hand the value itself to an editor who sets out to get it. Turn it on for people you would tell the value.

## What is kept out of results

An agent removes a secret's value from a page before the check's assertions read it, from a result before it sends it, and from every line it logs: as it is, URL-encoded, as JSON, HTML and Python write it, those quoted once more, and in base64. This covers what a server repeats by accident. It does not cover another encoding, part of a value, or what a script itself prints.

## Scripts

A synthetic check's script is given the secrets ticked on its check, and reads one as `params.secrets["name"]`. Each must have **Allow on agents that run synthetic checks** on. Such a run keeps no screenshot, no trace and no file its script returns.

A synthetic check's script runs inside the agent, and can read every secret that agent was given, whichever check it was for. It can send one anywhere. So a secret is not given to an agent that has a synthetic check, enabled or not, unless the secret allows it. For the same reason no synthetic check is tried, or run with **Run now**, on an agent that such a secret names. An agent that was given a secret keeps it in memory until it restarts: restart it before its first synthetic check. Run synthetic checks on an agent of their own where you can.
