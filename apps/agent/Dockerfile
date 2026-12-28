# LuxSwirl agent (health-check runner).
# Build context = repo root: `docker build -f apps/agent/Dockerfile .`
# Carries Playwright/Chromium (synthetic checks) + ping/iproute (network checks).
# ---- deps: the locked dependencies, built without shipping the tools that built them ----
# Poetry lives in its own venv here and never reaches the runtime image; the app's
# dependencies go into /opt/venv, created without pip, which is all production copies.
# Shipping pip/poetry put their vendored copies of urllib3, msgpack and setuptools in the
# image, and the release scan refuses those (FLEET-BUILD-DEPLOY-STANDARD, image leg).
FROM python:3.14-slim AS deps
ENV POETRY_VERSION=2.5.1 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_CACHE_DIR='/var/cache/pypoetry'
RUN python -m venv /opt/poetry && \
    /opt/poetry/bin/pip install --no-cache-dir "poetry==${POETRY_VERSION}" && \
    python -m venv --without-pip /opt/venv
WORKDIR /app
COPY apps/agent/pyproject.toml apps/agent/poetry.lock* /app/
RUN VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH \
    /opt/poetry/bin/poetry install --only main --no-root && rm -rf $POETRY_CACHE_DIR

# ---- code: the app's source at 644/755 (read for all, write for none but root), whatever the checkout's modes ----
# A checkout under umask 077 holds 600/700 files and directories, one under umask 002 group-writable
# ones; both are set to 644/755 here. Production copies the
# code from here root-owned, and the runtime user only has to read it.
FROM python:3.14-slim AS code
COPY apps/agent/app /code/app
COPY apps/shared /code/app/shared
RUN chmod -R u=rwX,go=rX /code

FROM python:3.14-slim AS production

WORKDIR /app

# Rebuilt once a day (the build passes today's date), so the OS packages never serve stale from cache.
ARG OS_UPGRADE_DATE
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        iputils-ping \
        iproute2 \
        curl \
        # The container's first process (ENTRYPOINT, below)
        tini \
        # Playwright (its Node needs libatomic1) and Chromium system dependencies; a
        # page with text crashes Chromium when the image holds no font
        libatomic1 \
        fontconfig \
        fonts-liberation \
        libnss3 \
        libnspr4 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libdbus-1-3 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libasound2 \
        libatspi2.0-0 \
        libwayland-client0 && \
    apt-get upgrade -y && \
    rm -rf /var/lib/apt/lists/*

# The base image's pip is a build tool the app never runs, and it vendors packages
# the scan refuses; the app's dependencies come from the deps stage's venv.
RUN python -m pip uninstall -y pip
COPY --from=deps /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

RUN useradd -m -u 1000 -s /bin/bash luxswirl

# The code stays root-owned; the runtime user owns only the paths it writes.
RUN mkdir -p /app/logs /app/reports /app/data && \
    chown luxswirl:luxswirl /app/logs /app/reports /app/data
USER luxswirl

# Chromium binary (cached unless poetry.lock changes the Playwright version).
RUN playwright install chromium
USER root

# app package -> /app/app. The shared SSOT (apps/shared) is baked over the app's
# 0-byte placeholder package app/shared, so it is imported as `app.shared.*`.
COPY --from=code /code/app /app/app
# The container healthcheck (luxarch --emit healthcheck): stdlib only, run with -I -S.
COPY apps/agent/scripts/healthcheck.py /app/scripts/healthcheck.py
ENV PYTHONPATH=/app

# Bytecode for the standard library, the installed packages and the app, compiled once here: the runtime user
# cannot write __pycache__, so without it every process recompiles its imports.
RUN python -m compileall -q -j 0 $(python -c 'import sysconfig; p = sysconfig.get_paths(); print(p["stdlib"], p["purelib"])') || true; python -m compileall -q -j 0 /app
USER luxswirl

# ---- The build stamp, last: it is another at every build, and no step above reads it ----
ARG BUILD_VERSION=dev
ARG BUILD_TIMESTAMP=unknown
ARG BUILD_COMMIT=local
ENV APP_VERSION=${BUILD_VERSION} \
    BUILD_TIMESTAMP=${BUILD_TIMESTAMP} \
    BUILD_COMMIT=${BUILD_COMMIT}
LABEL version="${BUILD_VERSION}" build_timestamp="${BUILD_TIMESTAMP}" commit="${BUILD_COMMIT}"
LABEL org.opencontainers.image.source="https://github.com/luxardolabs/luxswirl" \
      org.opencontainers.image.url="https://github.com/luxardolabs/luxswirl" \
      org.opencontainers.image.title="LuxSwirl Agent" \
      org.opencontainers.image.description="LuxSwirl monitoring agent — runs health checks (ping, HTTP, TCP, JSON, DNS, MySQL, PostgreSQL, synthetic) and reports results to the server." \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      org.opencontainers.image.version="${BUILD_VERSION}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIMESTAMP}"

# Liveness = the agent's own work, not a live process: the heartbeat sender touches
# /app/data/agent_health after every heartbeat the server accepts, and every minute
# until the next one is due, and the probe
# fails once it is older than 180 s (three heartbeats), so a wedged agent reads unhealthy.
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "-I", "-S", "/app/scripts/healthcheck.py", "alive", "/app/data/agent_health", "180"]

# A browser's processes outlive the driver that started them by a moment, and are then the
# first process's to clear. Python clears none, and each dead one counts against pids_limit until
# no check can start a process. tini clears them, hands SIGTERM on to the agent and exits with its
# status, which is 0 for a clean stop; -s: it clears them, and warns of nothing, where it is not
# the first process either (`init: true`, `docker run --init`).
ENTRYPOINT ["tini", "-s", "--"]
CMD ["python", "-m", "app.main"]

# ---- test: the production image plus the lock's dev group ----
# The suite runs on the same app layers production ships; `make test` builds this stage
# for the agent suite (TEST_SUITES). Production carries no installer, so poetry is put
# back from the deps stage to add the dev group to the same /opt/venv. Root, because
# that venv belongs to root.
FROM production AS test
USER root
COPY --from=deps /opt/poetry /opt/poetry
COPY apps/agent/pyproject.toml apps/agent/poetry.lock* /app/
RUN VIRTUAL_ENV=/opt/venv POETRY_VIRTUALENVS_CREATE=false \
    /opt/poetry/bin/poetry install --only dev --no-root --no-cache
COPY apps/agent/tests /app/tests
# Never a bare `pytest`: the canonical config is emitted per run by `make test` and
# mounted at /cfg/pytest.ini (the test block's mount).
CMD ["sh", "-c", "exec pytest -c /cfg/pytest.ini"]
