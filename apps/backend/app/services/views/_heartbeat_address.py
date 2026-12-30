"""The commands a heartbeat's job runs, as the form's panel and the check's show them."""


def address_calls(ping_path: str, panel: str) -> list[dict[str, str]]:
    """Each command: when the job runs it, and the path it calls. `panel` names the
    panel that shows them: two can be open at once, one with an address the other
    has replaced, and Copy takes an element by its id."""
    return [
        {
            "when": "When the job begins, to see how long it runs and be told of a run "
            "that hangs",
            "path": f"{ping_path}/start",
            "element_id": f"{panel}-started",
        },
        {
            "when": "When the job ends well",
            "path": ping_path,
            "element_id": f"{panel}-ran",
        },
        {
            "when": "When it fails, to be told at once. Add --data-binary @job.log to "
            "send the end of its log with the alert",
            "path": f"{ping_path}/fail",
            "element_id": f"{panel}-failed",
        },
        {
            "when": "In place of the last two, right after the job: its exit status",
            "path": f"{ping_path}/$?",
            "element_id": f"{panel}-exited",
        },
    ]
