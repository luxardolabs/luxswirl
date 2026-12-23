# LUXSWIRL-649: a network scan looks at every address, or fails and says why

- **Run again any scan of a subnet larger than a /24 made by an earlier release.** It could show hosts that were up as missing and open ports as closed, and still finish as completed.
- **A scan that could pass the 10-minute limit is refused when it is created** (addresses × `timeout` ÷ `max_concurrent`), over the web, the admin API and MCP. A `/20` fits the defaults; a `/16` needs `max_concurrent` 500 and `timeout` 4 or less. A script that queues larger scans splits them or sets both.
- **`max_concurrent` counts hosts over the whole subnet**, where it counted them for each /24, so a large scan takes longer than it did.
- **A scan ends in time with what it found.** Ports there was no time to try, on many hosts that drop connections, are named in each host's `ports_not_tried`; an earlier release failed such a scan and lost it.
- **Upgrade the agents**: the scan runs there. An agent also raises its own open-files limit at start, up to the container's hard limit; nothing to set.
