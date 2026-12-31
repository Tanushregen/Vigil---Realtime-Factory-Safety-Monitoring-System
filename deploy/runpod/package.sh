#!/usr/bin/env bash
# Run on your PC (Git Bash). Bundles the code, models, database, .env and an
# optional test video into one archive to copy to the pod.
#   bash deploy/runpod/package.sh [path/to/test.mp4]
# The archive holds your API keys and camera logins: copy it only to your pod.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="${VIGIL_PACKAGE:-$HOME/vigil-runpod/vigil-pod.tar.gz}"
VIDEO="${1:-}"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
PY="$ROOT/.venv/Scripts/python.exe"
[ -x "$PY" ] || PY=python3

cd "$ROOT"
git ls-files -co --exclude-standard | while IFS= read -r f; do
  case "$f" in recordings_tmp/*|clips_tmp/*|clipbuffer_tmp/*) continue ;; esac
  [ -f "$f" ] && printf '%s\n' "$f"
done | tar -cf - -T - | tar -xf - -C "$STAGE"

mkdir -p "$STAGE/backend/models"
cp backend/models/*.pt backend/models/*.ts "$STAGE/backend/models/" 2>/dev/null || true
if [ -d backend/models/identity ]; then cp -r backend/models/identity "$STAGE/backend/models/"; fi
rm -f "$STAGE"/backend/models/identity/*.part
# a consistent copy even while the app is writing to it
"$PY" -c "import sqlite3,sys; s=sqlite3.connect('backend/vigil.db'); d=sqlite3.connect(sys.argv[1]); s.backup(d); d.close()" "$STAGE/backend/vigil.db"
# settings that only make sense on this PC are left out
tr -d '\r' < .env | grep -vE '^(RECORDINGS_DIR|GO2RTC_HOST)=' > "$STAGE/.env"
if [ -n "$VIDEO" ]; then cp "$VIDEO" "$STAGE/test.mp4"; fi

# scripts edited on Windows must not reach Linux with Windows line endings
find "$STAGE" -name '*.sh' -exec sed -i 's/\r$//' {} +

mkdir -p "$(dirname "$OUT")"
tar -czf "$OUT" -C "$STAGE" .
echo "Wrote $OUT ($(du -h "$OUT" | cut -f1))"
