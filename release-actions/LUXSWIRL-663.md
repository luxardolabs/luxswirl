Heartbeats: migration 034 (`5d2c9b7e4f13`). Going back to an earlier release takes `downgrade c81e4f7a2d90` first, and that deletes every heartbeat with its history, since an earlier release cannot read their type: note their names and periods before, and give the jobs new addresses if they are made again.
Restart AI clients after the upgrade, so they list the six heartbeat tools.
