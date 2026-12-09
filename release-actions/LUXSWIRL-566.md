# LUXSWIRL-566: the second platform attack round

- **Agent tags hold no comma.** Registration, a pending agent's heartbeat and the admin API refuse an agent tag containing a comma (422 at registration; a heartbeat's declared tags are then not stored). Before upgrading, check every agent's `tags` in its `--config` file and replace any tag with a comma (`env,prod` becomes two tags, `env` and `prod`).
- **Usernames are ASCII.** A new username is letters A-Z, digits, `.`, `_` and `-`, and one differing from a taken username only in case is refused (409). Existing users keep their usernames and sign in as before.
- **Disabling a user ends their sessions and revokes their API tokens.** Reactivating the user brings neither back: they sign in again and make new tokens.
- **Exports carry each check's placement** (`assignment_mode`, `agent_selector`) and `uses_agent_interval`. An export from this release imported into an earlier one is refused entry by entry, since an earlier import takes no such field: import into the same release or later.
