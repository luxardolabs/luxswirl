# LUXSWIRL-610: an alert's outage or breach is told once and ended once

- **Nothing to run.** No migration; breaches and outages open at the upgrade carry on as the same episode.
- **Notification log retention keeps what an open episode needs.** `database.notification_logs_retention_days` still deletes old records, but keeps the newest record of a live outage, threshold or silence alert for a check or agent that still exists, whatever its age, so an outage longer than the retention still ends with its recovery. Records of deleted alerts, checks and agents, and of SSL expiry alerts, go at the retention as before.
- **Threshold alerts:** editing the threshold during a breach keeps the breach; the next result is judged against the new value, and a recovery is sent if it is now on the acceptable side.
- **Depends On:** a check that was down before its parent's outage and is still down after it is no longer announced a second time.
- **Status change alerts with `on_status` holding `success`:** a success is sent only once every agent running the check is up; another agent's success during an outage sends nothing.
