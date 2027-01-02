#!/usr/bin/env bash
# The Render image's main process (6.7, ADR 033): the API and nginx in one container.
#
#   1. writes nginx's client-IP rule from REAL_IP_HEADER / REAL_IP_FROM (or none)
#   2. starts the API (uvicorn) on 127.0.0.1:8000, reachable only from inside the container
#   3. waits until the API accepts connections, THEN starts nginx on 8080 (Render's PORT). A
#      wake-up from Render's sleep would otherwise serve the page while /api answers 502.
#   4. if either one stops, stops the other: the container exits and Render restarts it
#   5. on Render's stop signal (a deploy, a sleep): nginx finishes open requests, uvicorn drains
#
# Run with `bash` (the CMD), so a missing exec bit from a Windows checkout doesn't matter.
set -uo pipefail

run_dir=/tmp/qm-nginx
mkdir -p "$run_dir"

log() { echo "render-start: $*" >&2; }
die() { log "$*"; exit 1; }

# --- 1. The visitor's real address (the audit's deploy checklist) ----------------------------------
# Behind Render's proxy every connection comes from the proxy. nginx may take the visitor's address
# from a header, but only when the connection comes from an address in REAL_IP_FROM: anyone could
# send that header to an open server. Not set = no header is believed, so per-IP limits (sign-up,
# login) count all visitors together: stricter, never spoofable. nginx's access log shows which
# header the host sends and from where (peer=, deploy/nginx.conf; 11.1). Values are checked before they go into nginx's config.
real_ip_conf="$run_dir/real-ip.conf"
: >"$real_ip_conf"
if [ -n "${REAL_IP_HEADER:-}" ]; then
  [[ "$REAL_IP_HEADER" =~ ^[A-Za-z0-9-]+$ ]] || die "REAL_IP_HEADER must be a header name"
  [ -n "${REAL_IP_FROM:-}" ] || die "REAL_IP_HEADER needs REAL_IP_FROM (the proxy's addresses)"
  for cidr in $REAL_IP_FROM; do
    [[ "$cidr" =~ ^[0-9A-Fa-f.:/]+$ ]] || die "REAL_IP_FROM: '$cidr' is not an address or range"
    echo "set_real_ip_from $cidr;" >>"$real_ip_conf"
  done
  {
    echo "real_ip_header $REAL_IP_HEADER;"
    # With X-Forwarded-For: the last address that isn't one of the trusted proxies (a visitor can
    # put anything in front, but not behind, what the proxy adds).
    echo "real_ip_recursive on;"
  } >>"$real_ip_conf"
  log "client IP from $REAL_IP_HEADER, believed only from: $REAL_IP_FROM"
else
  log "REAL_IP_HEADER not set: per-IP limits see the proxy's address for every visitor"
fi

# --- 5. Stopping: set before anything starts, so a signal during the wait below is handled ------
api="" web=""
stop() {
  trap - TERM INT
  log "stop signal: finishing open requests"
  # QUIT = nginx's graceful stop (open requests, a streamed answer, finish); TERM to uvicorn gives
  # open requests 20 s (--timeout-graceful-shutdown), then the app's own shutdown (audit QM-14).
  [ -n "$web" ] && kill -QUIT "$web" 2>/dev/null
  [ -n "$api" ] && kill -TERM "$api" 2>/dev/null
  wait
  exit 0
}
trap stop TERM INT

# --- 2. The API -------------------------------------------------------------------------------------
# As the API image's CMD, but on 127.0.0.1: only nginx, in this container, can reach it. It trusts
# X-Forwarded-For from 127.0.0.1 only (FORWARDED_ALLOW_IPS in the image), which nginx sets.
uvicorn querymind.api.main:app --host 127.0.0.1 --port 8000 --proxy-headers --no-server-header \
  --timeout-graceful-shutdown 20 &
api=$!

# --- 3. Wait for it: uvicorn opens its port once the app's startup has finished --------------------
# Up to 10 minutes: importing the app takes ~7 s of CPU (measured on a laptop, 6.7), so on Render's
# 0.1 CPU about 1-2+ minutes after a sleep; 6.8 measures it there.
for _ in $(seq 1 1200); do
  if (exec 3<>/dev/tcp/127.0.0.1/8000) 2>/dev/null; then
    break
  fi
  kill -0 "$api" 2>/dev/null || { wait "$api"; die "the API stopped before it was ready (exit $?)"; }
  sleep 0.5
done
(exec 3<>/dev/tcp/127.0.0.1/8000) 2>/dev/null || die "the API wasn't ready after 10 minutes"
log "the API is up; starting nginx"

nginx -e stderr -c /etc/nginx/querymind/nginx.conf -g 'daemon off;' &
web=$!

# --- 4. If either one stops, stop the other -------------------------------------------------------
wait -n "$api" "$web"
code=$?
log "a process stopped (exit $code); stopping the container"
kill -TERM "$api" "$web" 2>/dev/null
wait
# Never exit 0 here: Render (and Docker's restart policy) must see that something went wrong.
exit $((code == 0 ? 1 : code))
