"""Which database the test suite talks to. One definition, imported by both.

A leaf module on purpose: `conftest.py` needs this value before collection (it
refuses to run against anything that is not a throwaway), and `fixtures/db.py`
is registered in `pytest_plugins`. Importing the plugin from conftest to reach
the constant would import it before pytest can rewrite its assertions —
`PytestAssertRewriteWarning: Module already imported so cannot be rewritten`,
which is a hard failure under `filterwarnings = error`. Nothing imports this
file as a plugin, so it can be imported as early as anything likes.
"""

from __future__ import annotations

import os

# A DEDICATED variable, NOT the application's own DATABASE__URL. The suite DROPs
# and recreates the public schema on first use, so reading the app's variable
# meant anyone with it exported — the ordinary state on a machine that also runs
# the dev stack — ran the whole suite against the dev database.
#
# `make test` sets it to `timescaledb-test:5432` on the run's own compose network.
# The test DB publishes no host port (each run is its own project), so the default
# below reaches a database only if you publish one there yourself.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://luxswirl_test:luxswirl_test@localhost:25432/luxswirl_test",
)


def _worker_url() -> str:
    """This pytest-xdist worker's own database, which the test-db plugin creates;
    the one above for a run in a single process."""
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    if worker == "master":
        return TEST_DATABASE_URL
    base, sep, query = TEST_DATABASE_URL.partition("?")
    return f"{base}_{worker}{sep}{query}"


# What the suite connects to. The app reads it as its own setting, so this module is
# imported before any of the app's code.
WORKER_DATABASE_URL = _worker_url()
os.environ["DATABASE__URL"] = WORKER_DATABASE_URL
