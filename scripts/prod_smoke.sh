#!/usr/bin/env bash
# Smoke test of the production stack (6.2), through nginx like a browser. CI runs it after
# `docker compose -f docker-compose.prod.yml up`; locally (Git Bash) the same:
#
#   bash scripts/prod_smoke.sh                 # http://127.0.0.1:8080
#   bash scripts/prod_smoke.sh http://host:port
#   EXPECT_HSTS=1 bash scripts/prod_smoke.sh https://<name>.onrender.com   # the Render image (6.7)
#   SMOKE_SIGNUP=0 bash scripts/prod_smoke.sh https://...   # skip the test sign-up (a live site)
#
# No LLM call: it checks the wiring (routes, headers, caching, a sign-up and its cookie), not answers.
set -euo pipefail

BASE="${1:-http://127.0.0.1:8080}"
EXPECT_HSTS="${EXPECT_HSTS:-0}"    # 1: the Render image (HTTPS only) must send HSTS; 0: must not
SMOKE_SIGNUP="${SMOKE_SIGNUP:-1}"  # 0: no test account (it would stay in a live database)
failures=0

pass() { echo "ok    $1"; }
fail() { echo "FAIL  $1"; failures=$((failures + 1)); }

# status <path> → the HTTP status code
status() { curl -s -o /dev/null -w '%{http_code}' "$BASE$1"; }
# header <path> <name> → that header's value ("" if absent)
header() { curl -s -D - -o /dev/null "$BASE$1" | grep -i "^$2:" | head -1 | cut -d' ' -f2- | tr -d '\r'; }

expect_status() {  # <path> <code> <why>
  local got
  got=$(status "$1")
  if [ "$got" = "$2" ]; then pass "$1 → $2 ($3)"; else fail "$1 → $got, expected $2 ($3)"; fi
}

expect_header() {  # <path> <header> <substring> <why>
  local got
  got=$(header "$1" "$2")
  if [[ "$got" == *"$3"* ]]; then pass "$1 $2 has '$3' ($4)"; else fail "$1 $2 is '$got', expected '$3' ($4)"; fi
}

# 1. The API, through nginx's /api/ prefix.
expect_status /api/health 200 "the API answers through nginx"
if curl -s "$BASE/api/health" | grep -q '"status":"ok"'; then pass "/api/health body"; else fail "/api/health body"; fi
# An unknown API route: the API's own error shape (audit QM-18), not FastAPI's {"detail": ...}.
if curl -s "$BASE/api/no-such-route" | grep -q '"error":"not_found"'; then
  pass "/api/no-such-route → our error shape"
else
  fail "/api/no-such-route body: $(curl -s "$BASE/api/no-such-route")"
fi

# 2. The app: page routes fall back to index.html, files that don't exist are 404s.
expect_status / 200 "the app"
expect_status /settings 200 "a page route gets index.html"
expect_status /explore/tables/orders 200 "a deep page route too"
expect_status /theme.js 200 "the first-paint theme script (public/)"
expect_status /assets/no-such-chunk.js 404 "a missing chunk is never index.html"
expect_status /no-such-file.js 404 "a missing file is never index.html"
# APP_ENV=prod (audit QM-C1): no map of the API for anyone who finds the server.
expect_status /api/docs 404 "no Swagger page in prod"
expect_status /api/redoc 404 "no ReDoc page in prod"
expect_status /api/openapi.json 404 "no OpenAPI schema in prod"

# 3. Security headers on every kind of response (they vanish if a location forgets the include).
asset=$(curl -s "$BASE/" | grep -o '/assets/index-[A-Za-z0-9_-]*\.js' | head -1)
if [ -n "$asset" ]; then pass "index.html names its entry chunk ($asset)"; else fail "no /assets/index-*.js in index.html"; fi
for path in / /settings /theme.js "$asset" /api/health /assets/no-such-chunk.js; do
  expect_header "$path" Content-Security-Policy "script-src 'self'" "CSP"
  expect_header "$path" X-Content-Type-Options nosniff "nosniff"
done
expect_header / Content-Security-Policy "frame-ancestors 'none'" "no framing"
# HSTS (6.7): only where the app is always HTTPS. On plain http://localhost it would be ignored,
# and a copy that leaked into the local web image would mean the two configs got mixed up.
if [ "$EXPECT_HSTS" = 1 ]; then
  for path in / "$asset" /api/health /assets/no-such-chunk.js; do
    expect_header "$path" Strict-Transport-Security "max-age=31536000" "HSTS"
  done
elif [ -z "$(header / Strict-Transport-Security)" ]; then
  pass "no HSTS on the plain-http stack"
else
  fail "HSTS sent on the plain-http stack"
fi

# 4. Caching: hashed chunks forever, everything else revalidated, a 404 never kept.
expect_header "$asset" Cache-Control immutable "hashed chunk cached for good"
expect_header / Cache-Control no-cache "index.html always revalidated"
expect_header /theme.js Cache-Control no-cache "unhashed file revalidated"
if [ -z "$(header /assets/no-such-chunk.js Cache-Control)" ]; then
  pass "a missing chunk's 404 isn't cached"
else
  fail "a missing chunk's 404 has a Cache-Control"
fi

# 5. A sign-up through nginx: 201, and the refresh cookie scoped to /api/auth, httpOnly.
if [ "$SMOKE_SIGNUP" = 1 ]; then
  email="smoke-$(date +%s)-$RANDOM@example.com"
  password="smoke-$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  signup=$(curl -s -D - -o /dev/null -H 'Content-Type: application/json' \
    -d "{\"email\":\"$email\",\"password\":\"$password\"}" "$BASE/api/auth/signup")
  if echo "$signup" | head -1 | grep -q ' 201'; then pass "sign-up → 201"; else fail "sign-up: $(echo "$signup" | head -1)"; fi
  cookie=$(echo "$signup" | grep -i '^set-cookie: qm_refresh=' | tr -d '\r')
  if [[ "$cookie" == *"Path=/api/auth"* && "$cookie" == *"HttpOnly"* ]]; then
    pass "refresh cookie: Path=/api/auth, HttpOnly"
  else
    fail "refresh cookie: '$cookie'"
  fi
  # A reply with a token is never cached (audit QM-18).
  if echo "$signup" | grep -i '^cache-control:' | grep -q 'no-store'; then
    pass "sign-up reply: Cache-Control no-store"
  else
    fail "sign-up reply has no 'Cache-Control: no-store'"
  fi
else
  echo "skip  the sign-up (SMOKE_SIGNUP=0)"
fi

echo
if [ "$failures" -eq 0 ]; then echo "prod smoke: all passed"; else echo "prod smoke: $failures failed"; exit 1; fi
