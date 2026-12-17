FROM node:26.13.1-bookworm-slim@sha256:0042e17d232a87a2cd485be1da7900fca4d10a4ad11b29e9285da1d2e54798c9 AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend ./
# The build puts the third-party licence notices beside index.html (frontend/third-party-licenses.js).
COPY THIRD_PARTY_LICENSES.md /THIRD_PARTY_LICENSES.md
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS builder

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app

COPY --from=uv /uv /uvx /bin/
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --no-editable

COPY app ./app
COPY scripts/backup_files.py scripts/write_backup_status.py scripts/recovery_drill_status.py scripts/verify_package.py ./scripts/
COPY scripts/package_target.py scripts/package_fingerprint.py ./scripts/
COPY docs/plugins/manifest.schema.json docs/plugins/registry-index.schema.json ./docs/plugins/
RUN uv sync --frozen --no-dev --no-editable \
    && chmod -R go-w /app/.venv

FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# The offline plugin authoring CLI creates and verifies local Git release tags.
# Debian security updates published after the pinned base image are applied at build time.
# apt, dpkg and ldconfig write timestamped logs and caches; they are removed so that two builds
# of the same commit yield the same file tree.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* /var/log/apt/* /var/log/dpkg.log /var/log/alternatives.log /var/cache/ldconfig/aux-cache

COPY --from=builder /app/.venv /app/.venv
COPY app ./app
# The runtime source package precedes the wheel on sys.path. Include its API-1 schemas here too.
COPY docs/plugins/manifest.schema.json docs/plugins/registry-index.schema.json ./app/core/
COPY --from=frontend /app/static ./app/static
COPY migrations ./migrations
COPY alembic.ini ./
COPY scripts ./scripts
# Ownership and mode are set here, not taken from the build context: the code stays root-owned
# and read-only for the runtime user, whatever the host's umask was. UID 10001 owns nothing on a
# volume, so the account's name is free to change without touching an existing install.
RUN chmod -R go-w /app/app /app/migrations /app/alembic.ini /app/scripts \
    && chmod +x /app/scripts/*.sh \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin healthos \
    && useradd --no-create-home --uid 10002 --shell /usr/sbin/nologin healthos-migrations \
    && install -d -o 10002 -g 10001 -m 0750 /var/lib/healthos/plugins/code /run/healthos-plugins \
    && install -d -o 10001 -g 10001 -m 0700 /var/lib/healthos/plugins/state /var/lib/healthos/plugins/secrets \
    && install -d -o 10002 -g 10002 -m 0700 /var/lib/healthos/plugin-helper

USER healthos

HEALTHCHECK --interval=10s --timeout=6s --start-period=20s --retries=12 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('APP_PORT', '8000') + '/health/live', timeout=5).read()"

ENTRYPOINT ["/app/scripts/docker-entrypoint.sh"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${APP_HOST:-127.0.0.1} --port ${APP_PORT:-8000} --no-access-log --no-proxy-headers --timeout-graceful-shutdown 5"]
