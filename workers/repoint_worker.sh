#!/usr/bin/env bash
# Repoint an existing Linux worker to a replacement coordinator server
set -euo pipefail
WORKER_DIR="${WORKER_DIR:-$HOME/freqai-worker}"
ENV_FILE="$WORKER_DIR/arena_db.env"
NEW_HOST="${1:-}"
NEW_FALLBACK="${2:-}"

if [[ -z "$NEW_HOST" ]]; then
  echo "Usage: $0 <NEW_SERVER_IP_OR_HOST> [FALLBACK_IP]" >&2
  exit 1
fi
if [[ ! -f "$ENV_FILE" ]]; then
  echo "[FAIL] File not found: $ENV_FILE" >&2; exit 1
fi

sed -i "s|^ARENA_DB_HOST=.*|ARENA_DB_HOST=${NEW_HOST}|" "$ENV_FILE"
if [[ -n "$NEW_FALLBACK" ]]; then
  sed -i "s|^ARENA_DB_HOST_FALLBACK=.*|ARENA_DB_HOST_FALLBACK=${NEW_FALLBACK}|" "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user restart freqai-arena-worker.service 2>/dev/null || true
fi
echo "[OK] Linux worker repointed to: ${NEW_HOST}"
