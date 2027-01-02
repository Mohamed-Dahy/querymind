# Deploying QueryMind

The live demo runs at **https://querymind.prod.page** on [blitz.cloud](https://blitz.cloud) (free plan,
servers in the EU, behind Cloudflare), with the database on [Neon](https://neon.tech) (free plan,
Postgres 16 + pgvector, Frankfurt).

```
browser ─► Cloudflare ─► blitz.cloud ─► one container ─────────────────────────────► Neon
                                        nginx :8080 (web app, CSP, /api proxy)      (TLS, verify-full)
                                          └► uvicorn 127.0.0.1:8000 (the API)
```

## What is in this folder

| File | What it does |
|---|---|
| `render.Dockerfile` | The one image: builds the web app (Node), installs the API (uv), runs both as a non-root user. Named after the host it was first written for (Render); blitz.cloud's build setting points at this path, so rename both together or not at all. |
| `render-start.sh` | The container's main process: the client-IP rule for nginx, then uvicorn, then nginx once the API is up; if either stops, the container stops. |
| `nginx.conf` | nginx's main config for this image (non-root, logs to the container's output). The site itself is `web/nginx/default.conf.template`, shared with the two-image stack. |
| `nginx-hsts.conf` | HSTS, added to this image only (the site is always HTTPS here). |
| `blitz.env.example` | Every environment variable set in blitz.cloud, secrets left empty. Checked by `tests/unit/test_blitz_env.py`. |
| `compose.render-test.yml` | CI only: runs this image at 512 MB against the prod stack's database, then `scripts/prod_smoke.sh`. |

## How the live app is set up

blitz.cloud keeps these in its dashboard, not in the repo:

1. **The app** is connected to this GitHub repo's `main` branch and **rebuilt on every push**. The build
   runs in this repo's own GitHub Actions (`.github/workflows/blitz-cloud.yml`, added by blitz.cloud's
   app).
2. **How it is built** (the app → Manage → Settings → Advanced): `deploy/render.Dockerfile`. blitz.cloud
   first proposed building `docker-compose.prod.yml` (two images + a setup job); that stack is for
   running on one server with Docker Compose, not here.
3. **Parts:** `api` switched **off** (the one image already contains the API). The `setup` step ("before
   each new version") has the command **`true`**, which does nothing: the database setup runs from the
   laptop (below), and the image has no `data/` folder.
4. **Environment variables:** exactly the names in `blitz.env.example`. The values left empty there come
   from your local `.env.neon`. Never set `POSTGRES_ADMIN_*` here: the API doesn't need the database
   owner.

## Setting up the database (from the laptop)

With `.env.neon` holding Neon's connection details and owner role:

```bash
uv run --env-file .env.neon python data/seed_northwind.py
uv run --env-file .env.neon python data/seed_chinook.py
uv run --env-file .env.neon python data/setup_app_db.py
uv run --env-file .env.neon python scripts/build_index.py --fake-embeddings
```

`--fake-embeddings`: the live demo searches the schema index by keyword only (no Google key), so the
index needs its words, not real vectors. Run it again after a schema or semantic-layer change.

## Good to know

- **The demo's model.** Visitors without their own key are answered by Groq's `openai/gpt-oss-120b`, and
  nothing calls Google: no `GOOGLE_API_KEY`, so tables are found by keyword search. Its free quota is
  small (10 requests a minute, 100 a day), so the caps are tight and "Build a board" needs the
  visitor's own key (Settings → Key).
- **It sleeps.** After 30 minutes without a visitor the app stops; the next visitor waits while it starts
  again. Watches and scheduled reports run only while it is awake. Never add a keep-alive ping: it would
  use up Neon's free compute hours.
- **Limits restart with it.** The demo's question caps are counted in memory, so each deploy and each wake
  starts them again; the LLM provider's own free quota is the real ceiling.
- **The visitor's IP.** nginx logs each request as `client=… peer=…` plus the headers that can carry an
  address (`xff=`, `cf=`, `xri=`). Per-IP limits (sign-up, login) use `client`. blitz.cloud's proxy
  connects from 10.244.0.0/16 and overwrites `X-Real-IP`, so `REAL_IP_HEADER=X-Real-IP` and
  `REAL_IP_FROM=10.244.0.0/16`: `client` is the visitor, `peer` the proxy. If the host changes its
  network, `peer=` shows a new range and `client=` falls back to the proxy (one shared limit, never spoofable).
- **Checking a deploy:** `EXPECT_HSTS=1 SMOKE_SIGNUP=0 bash scripts/prod_smoke.sh https://querymind.prod.page`
  (Git Bash). Two cache checks fail behind Cloudflare, which keeps `.js` files for 4 hours.
