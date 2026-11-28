# syntax=docker/dockerfile:1
# The web image (6.2 / U7.6): the built app (web/dist/) served by nginx, which also passes /api/*
# to the API. Build from this folder:
#
#   docker build -t querymind-web web
#   docker compose -f docker-compose.prod.yml up      # the whole stack
#
# Two stages: Node builds the app (types checked, as in CI), then only dist/ goes into a small
# nginx image that runs as a non-root user. No Node, no source, no node_modules in the result.

# Node 22, as web/.nvmrc. Debian, not Alpine: the build tools ship prebuilt binaries for glibc,
# and package-lock.json may not list the musl ones.
FROM node:22-bookworm-slim AS build
WORKDIR /web
# The packages first, in their own layer: a code change doesn't reinstall them.
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY . .
RUN npm run build

# nginx's official image that runs as the `nginx` user and listens on 8080.
FROM nginxinc/nginx-unprivileged:1.28-alpine AS runtime
# The site's config as a template: the image's start script fills in ${API_UPSTREAM}.
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY nginx/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY --from=build /web/dist /usr/share/nginx/html
# Where the API is. docker-compose.prod.yml: the `api` service; on AWS (6.3) the API container in
# the same task, which is 127.0.0.1:8000.
ENV API_UPSTREAM=127.0.0.1:8000
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
