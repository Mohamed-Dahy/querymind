# syntax=docker/dockerfile:1
# The API image (6.2): FastAPI + the agent, run by uvicorn as a non-root user.
#
#   docker build -t querymind-api .
#   docker compose -f docker-compose.prod.yml up      # the whole stack (db, setup, api, web)
#
# Two stages: `build` installs the exact packages of uv.lock into /app/.venv, `runtime` copies only
# that folder and the files the app reads at run time. No uv, no compiler, no tests, no docs, no
# .env in the final image (.dockerignore is an allow-list). Settings come from environment
# variables only (config.py also reads a .env, but there is none in here).

# Base images pinned by tag AND digest (6.7, audit checklist): the tag says which version, the
# digest makes a rebuild use exactly the same bytes, even if someone re-pushes the tag. Dependabot
# (docker) proposes the new digest when the tag moves.
# uv's own image, pinned to the version the lock file was made with: only its binary is used.
FROM ghcr.io/astral-sh/uv:0.11.12@sha256:3a59a3cdd5f7c217faa36e32dbc7fddbb0412889c2a0a5229f6d790e5a019dd7 AS uv

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
COPY --from=uv /uv /usr/local/bin/uv
# Compile .pyc files now (faster start), copy instead of hard-linking (the cache is a separate
# mount), and never download a Python: use the image's own 3.12.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# The packages first, in their own layer: a code change doesn't reinstall them.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
# Then the app itself, installed as a normal package (not editable: the venv holds a copy, with
# its data files such as llm/prices.yaml).
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime
# A fixed, unprivileged user: if the app were ever tricked into running something, it couldn't
# change the image or read root's files.
RUN groupadd --system --gid 10001 querymind \
    && useradd --system --uid 10001 --gid querymind --no-create-home --shell /usr/sbin/nologin querymind
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# What the app reads from the working directory (config.py's relative paths): the semantic
# layers with their dictionaries and examples, and the evals lab's results (else /evals is 503).
COPY semantic_layer ./semantic_layer
COPY evals/snapshot.json ./evals/snapshot.json
# The one-shot `setup` service runs these with this same image (docker-compose.prod.yml).
COPY data/seed_northwind.py data/seed_chinook.py data/setup_app_db.py ./data/
COPY scripts/build_index.py ./scripts/
# The seeds download their SQL into data/raw/: the one folder the app's user may write.
RUN mkdir -p data/raw && chown querymind:querymind data/raw
# FORWARDED_ALLOW_IPS: whose X-Forwarded-For uvicorn believes (the caller's IP, for the per-IP
# rate limits). Only a proxy beside it by default; docker-compose.prod.yml widens it to its
# private network, where only nginx can reach the API.
# SSL_CERT_FILE: where OpenSSL finds the trusted CAs for `sslrootcert=system` (POSTGRES_SSLMODE=
# verify-full, and users' databases on verify-full in db/remote.py). psycopg's wheel brings its own
# libpq and OpenSSL, whose built-in CA folder may not be Debian's: on Windows it rejected every
# certificate until this was set (6.7). Naming Debian's bundle makes it certain here too.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FORWARDED_ALLOW_IPS=127.0.0.1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
USER querymind
EXPOSE 8000
# Liveness only: /health touches neither the database nor the LLM. No curl in a slim image.
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
# One process on purpose: the rate limits and the onboarding threads live in its memory (5.6,
# 5.10), so several workers would each count on their own. Scale with more containers later.
# --timeout-graceful-shutdown 20: at a stop, open requests (a stream) get 20 s, then the app
# shuts down: it waits for the scheduler's running watch before closing its pool (audit QM-14).
CMD ["uvicorn", "querymind.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header", "--timeout-graceful-shutdown", "20"]
