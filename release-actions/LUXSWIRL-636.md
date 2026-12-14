# LUXSWIRL-636: a check placed by selector does not share a series

- **A check placed by selector does not share a series.** A replicate or distribute check is refused (`409`, `CHECK_NAME_TAKEN`, naming the agent) when an agent it would run on already runs a check of its name, type and target host, and an agent's own check is refused where such a placed check runs. Checks made from a scan skip a host that a placed check already covers. An agent that joins a selector's pool later is not judged.
