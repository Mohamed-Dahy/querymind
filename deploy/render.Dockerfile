# syntax=docker/dockerfile:1
# The Render image (6.7, ADR 033): the web app, nginx and the API in ONE container, because a
# Render free web service runs one container and the app needs one origin (the SameSite=Strict
# refresh cookie, the CSP, the streamed answers). Built by Render from the repo root:
#
#   docker build -f deploy/render.Dockerfile -t querymind-render .
#   # CI runs it at Render's free size against the prod stack's database (deploy/compose.render-test.yml)
#
# The two images of docker-compose.prod.yml (Dockerfile, web/Dockerfile) stay as they are; this one
# repeats their stages and reuses their files (the nginx site config, the security headers):
#   web    Node builds web/dist/ (types checked), as web/Dockerfile
#   build  uv installs uv.lock's packages into /app/.venv, as Dockerfile
#   final  Python 3.12 + Debian's nginx, both run by deploy/render-start.sh as a non-root user
# No data/ or scripts/: the setup runs from the laptop against Neon (6.3). No .env: settings come
# from Render's environment variables (render.yaml).

# Pinned by tag and digest, as the other two Dockerfiles (Dependabot moves the digests).
FROM ghcr.io/astral-sh/uv:0.11.12@sha256:3a59a3cdd5f7c217faa36e32dbc7fddbb0412889c2a0a5229f6d790e5a019dd7 AS uv

FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY web/ .
RUN npm run build

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS final
# Debian's nginx (with the real_ip module). The web image's nginx is Alpine (musl): it can't run
# this glibc Python venv, so the two can't share a base image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nginx \
    && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled /etc/nginx/conf.d /usr/share/nginx/html
RUN groupadd --system --gid 10001 querymind \
    && useradd --system --uid 10001 --gid querymind --no-create-home --shell /usr/sbin/nologin querymind
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY semantic_layer ./semantic_layer
COPY evals/snapshot.json ./evals/snapshot.json

# nginx: our main config, the web image's site config with the API in this container, and the web
# image's security headers plus HSTS (Render is HTTPS only).
COPY deploy/nginx.conf /etc/nginx/querymind/nginx.conf
COPY web/nginx/default.conf.template /etc/nginx/querymind/site.conf.template
COPY web/nginx/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY deploy/nginx-hsts.conf /etc/nginx/querymind/hsts.conf
# The site template's one variable, filled in now (the API's address never changes here). Then:
# no ${...} left, and nginx itself checks the whole config (the build fails on a mistake).
RUN sed 's|${API_UPSTREAM}|127.0.0.1:8000|' /etc/nginx/querymind/site.conf.template \
        > /etc/nginx/querymind/site.conf \
    && ! grep -n '\${' /etc/nginx/querymind/site.conf \
    && cat /etc/nginx/querymind/hsts.conf >> /etc/nginx/snippets/security-headers.conf \
    && mkdir -p /tmp/qm-nginx && : > /tmp/qm-nginx/real-ip.conf \
    && nginx -t -e stderr -c /etc/nginx/querymind/nginx.conf \
    && rm -rf /tmp/qm-nginx
COPY --from=web /web/dist /usr/share/nginx/html
COPY deploy/render-start.sh /usr/local/bin/render-start.sh

# As the API image: FORWARDED_ALLOW_IPS trusts nginx's X-Forwarded-For (127.0.0.1, this
# container); SSL_CERT_FILE lets libpq check Neon's certificate (POSTGRES_SSLMODE=verify-full).
# PORT: where Render sends the traffic; nginx listens on 8080 (the site config), so say so.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FORWARDED_ALLOW_IPS=127.0.0.1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PORT=8080
USER querymind
EXPOSE 8080
# Both at once: nginx answers /api/health only if the API behind it does. (Render uses its own
# health check, render.yaml's healthCheckPath; this one is for Docker and CI.)
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=2)"]
CMD ["bash", "/usr/local/bin/render-start.sh"]
