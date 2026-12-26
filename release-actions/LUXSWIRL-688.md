Email subjects change for every alert with no custom subject: `[DOWN] Production API - https://api.example.com/health` is now `🔴 DOWN: Production API - Connection timeout`. Tell users before the upgrade: a mail rule that matches `[DOWN]` or `[UP]` with its brackets, or looks for the check's address in the subject, needs editing. Match the word (`DOWN:`, `UP:`) instead; the address is in the message.

A slow answer and a certificate about to expire, once `[UP]`, are now `⚠️ SLOW:` (or `⚠️ LATENCY:`) and `⚠️ CERTIFICATE:`, and their ends `✅ LATENCY OK:` and `✅ CERTIFICATE OK:`. A silent check that reports again is `✅ REPORTING:`, and an agent that is back `✅ ONLINE:`. A rule that waits for `UP` to close these needs those words.

A From Email that is an address with no name is now sent as `LuxSwirl <address>`; one with a name is unchanged, and the stored setting is not touched. A rule that matches the whole From line needs editing.

Custom subjects, `{{STATUS}}`, webhooks and Home Assistant payloads are unchanged.
