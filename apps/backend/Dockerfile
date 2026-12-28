# LuxSwirl backend (FastAPI server + HTMX portal).
# Build context = repo root: `docker build -f apps/backend/Dockerfile .`
# No Playwright/Chromium here — synthetic checks run in the agent image only.
# The app directory within the repo-root build context, for the css stage below.
ARG APP_DIR=apps/backend

# luxarch:css-stage asset v2 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit css-stage`.
# ---- css: compile the stylesheet; only its output reaches the app image (luxarch --doc FLEET-BUILD-DEPLOY-STANDARD) ----
# Paste above your app stage, then copy ONLY the output into it:
#   COPY --from=css /build/app/static/css/app.css /app/app/static/css/app.css
# Node, node_modules and the Tailwind toolchain never reach the runtime image.
# APP_DIR is the app's directory WITHIN the build context; unset, it is the context itself. When the
# image builds from a wider context than the app (`-f apps/backend/Dockerfile` from the repo root, to
# vendor a shared package), bind it ONCE above the Dockerfile's first FROM, outside this block:
#   ARG APP_DIR=apps/backend
# The COPY --from line above is unchanged: the stage lays the app directory out at /build either way.
FROM node:24-slim AS css
ARG APP_DIR
WORKDIR /build
COPY ${APP_DIR:-.}/package.json ${APP_DIR:-.}/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ${APP_DIR:-.}/ .
RUN npm run build:css
# ---- end css stage ----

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
COPY apps/backend/pyproject.toml apps/backend/poetry.lock* /app/
RUN VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH \
    /opt/poetry/bin/poetry install --only main --no-root && rm -rf $POETRY_CACHE_DIR

# ---- code: the app's source at 644/755 (read for all, write for none but root), whatever the checkout's modes ----
# A checkout under umask 077 holds 600/700 files and directories, one under umask 002 group-writable
# ones; both are set to 644/755 here. Production copies the
# code from here root-owned, and the runtime user only has to read it.
FROM python:3.14-slim AS code
COPY apps/backend/app /code/app
COPY apps/shared /code/app/shared
COPY apps/backend/alembic /code/alembic
COPY apps/backend/alembic.ini /code/alembic.ini
RUN chmod -R u=rwX,go=rX /code

FROM python:3.14-slim AS production

WORKDIR /app

# Rebuilt once a day (the build passes today's date), so the OS packages never serve stale from cache.
ARG OS_UPGRADE_DATE
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        curl \
        iputils-ping \
        iproute2 && \
    apt-get upgrade -y && \
    rm -rf /var/lib/apt/lists/*

# The base image's pip is a build tool the app never runs, and it vendors packages
# the scan refuses; the app's dependencies come from the deps stage's venv.
RUN python -m pip uninstall -y pip
COPY --from=deps /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

RUN useradd -m -u 1000 -s /bin/bash luxswirl

EXPOSE 9000

# The code stays root-owned; the runtime user owns only the paths it writes.
RUN mkdir -p /app/logs /app/reports /app/data && \
    chown luxswirl:luxswirl /app/logs /app/reports /app/data

# app package -> /app/app ; alembic at component root. The shared SSOT (apps/shared)
# is baked over the app's 0-byte placeholder package app/shared, so it is imported
# as `app.shared.*`.
COPY --from=code /code/app /app/app
# The stylesheet the css stage compiled from this same source (gitignored on the host).
COPY --from=css /build/app/static/css/app.css /app/app/static/css/app.css
COPY --from=code /code/alembic /app/alembic
COPY --from=code /code/alembic.ini /app/alembic.ini
# The container healthcheck (luxarch --emit healthcheck): stdlib only, run with -I -S.
COPY apps/backend/scripts/healthcheck.py /app/scripts/healthcheck.py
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
      org.opencontainers.image.title="LuxSwirl Backend" \
      org.opencontainers.image.description="LuxSwirl monitoring server — REST API, web dashboard, and Prometheus metrics (FastAPI + TimescaleDB)." \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      org.opencontainers.image.version="${BUILD_VERSION}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIMESTAMP}"

CMD ["python", "-m", "app.main"]

# ---- test: the production image plus the lock's dev group ----
# The suite runs on the same app layers production ships (FLEET-BUILD-DEPLOY-STANDARD;
# `make test-build` builds this stage as the image block's TEST_IMAGE). Production carries
# no installer, so poetry is put back from the deps stage to add the dev group to the
# same /opt/venv. Root, because that venv belongs to root.
FROM production AS test
USER root
COPY --from=deps /opt/poetry /opt/poetry
COPY apps/backend/pyproject.toml apps/backend/poetry.lock* /app/
RUN VIRTUAL_ENV=/opt/venv POETRY_VIRTUALENVS_CREATE=false \
    /opt/poetry/bin/poetry install --only dev --no-root --no-cache
# The emitted migration-chain verifier (`make db-verify`) and the suite itself.
COPY apps/backend/scripts /app/scripts
COPY apps/backend/tests /app/tests
# /app resolves `app.*`; /app/tests resolves `fixtures.*`. The canonical
# pytest config carries no `pythonpath`, so the path is the image's job.
ENV PYTHONPATH=/app:/app/tests
# Never a bare `pytest`: the canonical config is emitted per run by `make test` and
# mounted at /cfg/pytest.ini (the test block's mount); without it pytest exits rather
# than running unconfigured.
CMD ["sh", "-c", "exec pytest -c /cfg/pytest.ini"]
