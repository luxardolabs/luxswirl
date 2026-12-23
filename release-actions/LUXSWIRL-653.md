# LUXSWIRL-653: a global alert covers every check

- **Migration 030.** `setup.sh` runs it; by hand, `alembic -c /app/alembic.ini upgrade head` as for any release. Under a second on 2,000 checks and 4.5 million results once they are in the database's cache, with no long lock.
- **Global alerts already set up start to watch the checks they had missed**: every check made before the alert, or while it was disabled. Expect more notifications from then on. A check the alert watches that is already down, slow or silent at the upgrade is not told of; its next outage is. One that is disabled or outside the alert's filters at the upgrade is told of as soon as the alert watches it and it is down. A certificate already inside an SSL alert's window is told once.
- **A global alert unticked on a check before the upgrade covers it again.** Untick it once more, and it stays off.
- **An outage that ended while its alert was disabled or switched off no longer hides the next one.** Any alert that was off through such an end may tell of an outage already under way at the upgrade, once.
- **An alert's `check_filters` narrow it.** They were stored and not applied.
- **An email provider made through the API without `security` uses STARTTLS**, where it sent without encryption. For a relay with no STARTTLS, set `security` to `none`.
- **Creating a global alert with `check_ids` is refused** (422).
- **Going back to 2026.12.1** takes one command first, with this release still in place: docs/deployment/installation.md, "Upgrading". Without it, the older release's own upgrade step fails on a revision it does not know. A global alert disabled at that moment watches every check made after it once it is enabled again, those it was disabled for included.
