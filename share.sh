#!/usr/bin/env bash
# Give a running VIGIL a public HTTPS address (a Cloudflare quick tunnel), for testing.
# Anyone with the address reaches the sign-in page, so use strong passwords.
#   bash share.sh          start and print the address
#   bash share.sh stop     take it offline
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
if [ -x .node/bin/node ]; then export PATH="$ROOT/.node/bin:$PATH"; fi
T="tmux -L vigil"

$T kill-session -t share 2>/dev/null || true
$T kill-session -t tunnel 2>/dev/null || true
if [ "${1:-start}" = stop ]; then echo "[vigil] the public address is off"; exit 0; fi

curl -fs -m 5 localhost:8000/health >/dev/null || { echo "Start VIGIL first: bash start.sh start" >&2; exit 1; }
if [ ! -x cloudflared ]; then
  curl -fL -o cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x cloudflared
fi

# the built app, not the development server, is what faces the internet
(cd frontend && npm run build >/dev/null)
$T new -d -s share "cd '$ROOT/frontend' && npx vite preview --host 127.0.0.1 --port 4173 --strictPort 2>&1 | tee ../share.log"
: > tunnel.log
$T new -d -s tunnel "cd '$ROOT' && ./cloudflared tunnel --no-autoupdate --url http://127.0.0.1:4173 2>&1 | tee tunnel.log"

for _ in $(seq 30); do
  url="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' tunnel.log | head -1 || true)"
  [ -n "$url" ] && break
  sleep 2
done
[ -n "${url:-}" ] || { echo "No address yet; see tunnel.log" >&2; exit 1; }
echo "[vigil] open $url"
