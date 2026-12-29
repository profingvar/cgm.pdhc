#!/usr/bin/env bash
# ============================================================
# cgm.pdhc — start.sh  (containerised, ticket #162 / Option C #157, 2026-05-25)
# App + DB both run as Docker containers (compose project "cgm_portal").
#   - restart: unless-stopped -> survives reboots (#154)
#   - image carries its own Python -> immune to host brew upgrades (#153)
# Replaces the bare-metal gunicorn model (start.sh.baremetal.bak.20260525).
# NEVER kill -9 the Colima-forwarded DB port (9081) — that breaks Docker.
# ============================================================
set -uo pipefail
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
APP_DIR="$PROJECT_DIR/cgm_portal"
APP_PORT=9080

info() { echo -e "\033[0;32m[CGM]\033[0m $*"; }
err()  { echo -e "\033[0;31m[CGM]\033[0m $*"; }
dc()   { docker-compose "$@"; }

info "=== cgm.pdhc starting (containerised) ==="
unset DOCKER_HOST || true
docker context use colima >/dev/null 2>&1 || true
if ! docker info >/dev/null 2>&1; then
    err "Docker not running — run restart_all.sh first."
    exit 1
fi

cd "$APP_DIR"

# Legacy cleanup: stop any leftover bare-metal gunicorn holding :9080.
if [ -f "$APP_DIR/gunicorn.pid" ]; then
    kill "$(cat "$APP_DIR/gunicorn.pid")" 2>/dev/null || true
    rm -f "$APP_DIR/gunicorn.pid"
    info "stopped legacy bare-metal gunicorn (pid file)"
fi
# Belt-and-braces: a non-docker listener on 9080 only (never touch 9081).
for lp in $(lsof -nP -iTCP:"$APP_PORT" -sTCP:LISTEN -t 2>/dev/null); do
    if ! ps -p "$lp" -o command= 2>/dev/null | grep -qi docker; then
        kill "$lp" 2>/dev/null || true
        info "freed stray non-docker listener on :$APP_PORT (pid $lp)"
    fi
done

info "bringing up db + app containers..."
dc up -d 2>&1 | tail -6

info "waiting for /api/v1/health on 127.0.0.1:$APP_PORT ..."
ok=0
for i in $(seq 1 30); do
    if curl -sf -m 4 "http://127.0.0.1:$APP_PORT/api/v1/health" >/dev/null 2>&1; then ok=1; break; fi
    sleep 2
done
if [ "$ok" = "1" ]; then
    info "=== cgm.pdhc up (containerised) on 127.0.0.1:$APP_PORT ==="
    info "  app: docker container cgm_portal_app (restart=unless-stopped)"
    info "  db:  docker container cgm_portal_db  (port 9081, loopback)"
else
    err "NOT healthy after 60s. Last app logs:"
    dc logs --tail 30 app
    exit 1
fi
