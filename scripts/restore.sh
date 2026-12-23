#!/usr/bin/env bash
# FreqAI Arena — Encrypted Backup Restore Script
# Decrypts .tar.gz.enc created by backup.sh and restores secrets, configs, winner state,
# rollback files, trained models, weekly results, SQLite trade history, and PostgreSQL dumps.
set -euo pipefail

FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
SECRETS_DIR="${SECRETS_DIR:-$HOME/.config/freqai-secrets}"
PASS_FILE=""
SKIP_PG=0
BACKUP_FILE=""

usage() {
  cat <<'USAGE'
Usage: ./scripts/restore.sh <backup.tar.gz.enc> [options]

Options:
  --passphrase-file FILE     Read decryption passphrase from FILE (non-interactive)
  --freqtrade-dir DIR        Target Freqtrade directory (default: ~/freqtrade)
  --secrets-dir DIR          Target secrets directory (default: ~/.config/freqai-secrets)
  --skip-pg                  Skip PostgreSQL restore
  -h, --help                 Show this help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --passphrase-file) PASS_FILE="$2"; shift 2 ;;
    --freqtrade-dir) FREQTRADE_DIR="$2"; shift 2 ;;
    --secrets-dir) SECRETS_DIR="$2"; shift 2 ;;
    --skip-pg) SKIP_PG=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "[FAIL] Unknown option: $1" >&2; exit 1 ;;
    *) BACKUP_FILE="$1"; shift ;;
  esac
done

if [[ -z "$BACKUP_FILE" || ! -f "$BACKUP_FILE" ]]; then
  echo "[FAIL] Backup file not found: ${BACKUP_FILE:-<none>}" >&2
  usage
  exit 1
fi

if [[ -n "$PASS_FILE" ]]; then
  PASS="$(tr -d '\r\n' < "$PASS_FILE")"
else
  read -rs -p "Enter backup decryption passphrase: " PASS; echo
fi

STAGING="$(mktemp -d)"
cleanup() {
  rm -rf "$STAGING"
  unset PASS 2>/dev/null || true
}
trap cleanup EXIT

echo "[INFO] Decrypting backup archive..."
if ! openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$BACKUP_FILE" -pass "pass:$PASS" | tar -xzf - -C "$STAGING"; then
  echo "[FAIL] Decryption or extraction failed (wrong passphrase or corrupted archive)." >&2
  exit 1
fi

mkdir -p "$SECRETS_DIR" "$FREQTRADE_DIR/user_data/models" "$FREQTRADE_DIR/arena"
chmod 700 "$SECRETS_DIR"

# 1. Restore secrets with strict 0600 permissions
for f in binance_demo.env binance_live.env arena_db.env; do
  if [[ -f "$STAGING/secrets/$f" ]]; then
    cp "$STAGING/secrets/$f" "$SECRETS_DIR/$f"
    chmod 600 "$SECRETS_DIR/$f"
    echo "[OK]   Restored secret: $SECRETS_DIR/$f (0600)"
  fi
done
if [[ -f "$STAGING/secrets/pg_credentials.env" ]]; then
  cp "$STAGING/secrets/pg_credentials.env" "$FREQTRADE_DIR/pg_credentials.env"
  chmod 600 "$FREQTRADE_DIR/pg_credentials.env"
  echo "[OK]   Restored secret: $FREQTRADE_DIR/pg_credentials.env (0600)"
fi

# 2. Restore Freqtrade configs
for f in config_arena_futures.json config_arena_live.json config_arena_local_demo.json; do
  if [[ -f "$STAGING/config/$f" ]]; then
    cp "$STAGING/config/$f" "$FREQTRADE_DIR/user_data/$f"
    chmod 600 "$FREQTRADE_DIR/user_data/$f"
    echo "[OK]   Restored config: $FREQTRADE_DIR/user_data/$f (0600)"
  fi
done
# Re-apply protective order settings after restore so an old backup cannot drop exchange stops.
RESTORE_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if command -v python3 >/dev/null 2>&1; then
  FREQTRADE_DIR="$FREQTRADE_DIR" RESTORE_SCRIPT_DIR="$RESTORE_SCRIPT_DIR" python3 - <<'PY'
import json, os, sys
from pathlib import Path
ft = Path(os.environ["FREQTRADE_DIR"])
sys.path.insert(0, os.environ["RESTORE_SCRIPT_DIR"])
import trading_mode as tm
mapping = {
    "config_arena_local_demo.json": "local_demo",
    "config_arena_futures.json": "binance_demo",
    "config_arena_live.json": "live",
}
for name, mode in mapping.items():
    tm.ensure_config_trading_blocks(ft / "user_data" / name, mode)
PY
fi

# 3. Restore SQLite trade DBs
shopt -s nullglob
for db in "$STAGING/db/"*.sqlite*; do
  cp "$db" "$FREQTRADE_DIR/user_data/"
  echo "[OK]   Restored SQLite DB: $(basename "$db")"
done

# 4. Restore active winner, rollback state files, weekly results_auto, and ALL trained winner models
for wf in "$STAGING/arena/active_winner_futures.json"* "$STAGING/arena/active_winner.json"*; do
  if [[ -f "$wf" ]]; then
    cp "$wf" "$FREQTRADE_DIR/arena/$(basename "$wf")"
  fi
done
if [[ -d "$STAGING/arena/results_auto" ]]; then
  mkdir -p "$FREQTRADE_DIR/arena/results_auto"
  cp -a "$STAGING/arena/results_auto/." "$FREQTRADE_DIR/arena/results_auto/"
  echo "[OK]   Restored weekly results & reports (results_auto/)."
fi
RESTORED_MODELS=0
for mdir in "$STAGING/models/ft20_"*; do
  if [[ -d "$mdir" ]]; then
    mname="$(basename "$mdir")"
    rm -rf "$FREQTRADE_DIR/user_data/models/$mname"
    cp -a "$mdir" "$FREQTRADE_DIR/user_data/models/$mname"
    RESTORED_MODELS=$((RESTORED_MODELS + 1))
    echo "[OK]   Restored trained model directory: $mname"
  fi
done
shopt -u nullglob

# Rebase model_path inside active_winner_futures.json if it pointed to an old user's HOME
if [[ -f "$FREQTRADE_DIR/arena/active_winner_futures.json" ]] && command -v python3 >/dev/null 2>&1; then
  FREQTRADE_DIR="$FREQTRADE_DIR" python3 - <<'PY'
import json, os, pathlib
ft = pathlib.Path(os.environ["FREQTRADE_DIR"])
wp = ft / "arena" / "active_winner_futures.json"
w = json.loads(wp.read_text(encoding="utf-8"))
mp = str(w.get("model_path", ""))
if mp and "user_data/models/" in mp:
    rel = "user_data/models/" + mp.split("user_data/models/", 1)[1]
    if (ft / rel).exists() and mp != str(ft / rel) and mp != rel:
        w["model_path"] = rel
        wp.write_text(json.dumps(w, indent=2) + "\n", encoding="utf-8")
        print(f"[OK]   Rebased active_winner_futures.json model_path -> {rel}")
PY
fi

# 5. Restore PostgreSQL dumps
restore_pg() {
  local label="$1" dump="$2" host="$3" port="$4" db="$5" user="$6" pass="$7"
  [[ -f "$dump" ]] || return 0
  if ! command -v pg_restore >/dev/null 2>&1; then
    echo "[WARN] pg_restore not found; skipping $label."
    return 0
  fi
  if PGPASSWORD="$pass" pg_restore --clean --if-exists --no-owner --no-privileges -h "$host" -p "$port" -U "$user" -d "$db" "$dump" 2>/dev/null; then
    echo "[OK]   PostgreSQL database restored: $label ($db)."
  else
    echo "[WARN] PostgreSQL restore finished with warnings for $label — check database permissions."
  fi
}

if [[ "$SKIP_PG" -eq 0 ]]; then
  if [[ -f "$STAGING/postgres/freqai_arena.dump" && -f "$SECRETS_DIR/arena_db.env" ]]; then
    (
      set -a
      # shellcheck disable=SC1090
      source "$SECRETS_DIR/arena_db.env"
      set +a
      restore_pg "freqai_arena" "$STAGING/postgres/freqai_arena.dump" "${ARENA_DB_HOST:-127.0.0.1}" "${ARENA_DB_PORT:-5432}" "${ARENA_DB_NAME:-freqai_arena}" "${ARENA_DB_USER:-arena_worker}" "${ARENA_DB_PASS:-}"
    )
  fi
  if [[ -f "$STAGING/postgres/freqai_hub.dump" && -f "$FREQTRADE_DIR/pg_credentials.env" ]]; then
    (
      set -a
      # shellcheck disable=SC1090
      source "$FREQTRADE_DIR/pg_credentials.env"
      set +a
      restore_pg "freqai_hub" "$STAGING/postgres/freqai_hub.dump" "${PGHOST:-127.0.0.1}" "${PGPORT:-5432}" "${PGDATABASE:-freqai_hub}" "${PGUSER:-freqai}" "${PGPASSWORD:-}"
    )
  fi
fi

# Restore trading mode only for demo modes. Live always needs typed LIVE on the new machine.
if [[ -f "$STAGING/state/trading_mode.json" ]]; then
  mkdir -p "$HOME/.local/share/freqai-arena"
  python3 - <<PY
import json, pathlib
src = pathlib.Path("$STAGING/state/trading_mode.json")
dst = pathlib.Path("$HOME/.local/share/freqai-arena/trading_mode.json")
data = json.loads(src.read_text(encoding="utf-8"))
mode = data.get("mode")
if mode in ("local_demo", "binance_demo"):
    data["confirm_old_off"] = False
    dst.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    dst.chmod(0o600)
    print(f"[OK]   Restored demo trading mode: {mode}")
else:
    if dst.exists():
        dst.unlink()
    print("[INFO] Live mode was not restored. The new machine must type LIVE again before live trading.")
PY
fi

echo ""
echo "[OK]   Restore complete."
