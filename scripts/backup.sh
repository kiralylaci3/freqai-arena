#!/usr/bin/env bash
# FreqAI Arena — Encrypted Backup Script (AES-256-CBC + PBKDF2 via OpenSSL)
# Never prints secrets or passphrases. Output file is chmod 600.
set -euo pipefail

FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
SECRETS_DIR="${SECRETS_DIR:-$HOME/.config/freqai-secrets}"
OUT_FILE=""
PASS_FILE=""
SKIP_PG=0

usage() {
  cat <<'USAGE'
Usage: ./scripts/backup.sh [options]

Options:
  -o, --output FILE          Output .tar.gz.enc path (default: ~/freqai-arena-backup-YYYYMMDD-HHMMSS.tar.gz.enc)
  --passphrase-file FILE     Read encryption passphrase from FILE (non-interactive)
  --freqtrade-dir DIR        Freqtrade directory (default: ~/freqtrade)
  --secrets-dir DIR          Secrets directory (default: ~/.config/freqai-secrets)
  --skip-pg                  Skip PostgreSQL dumps (for offline/test mode)
  -h, --help                 Show this help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -o|--output) OUT_FILE="$2"; shift 2 ;;
    --passphrase-file) PASS_FILE="$2"; shift 2 ;;
    --freqtrade-dir) FREQTRADE_DIR="$2"; shift 2 ;;
    --secrets-dir) SECRETS_DIR="$2"; shift 2 ;;
    --skip-pg) SKIP_PG=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[FAIL] Unknown option: $1" >&2; exit 1 ;;
  esac
done

if ! command -v openssl >/dev/null 2>&1; then
  echo "[FAIL] openssl is required but not installed." >&2
  exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
OUT_FILE="${OUT_FILE:-$HOME/freqai-arena-backup-${STAMP}.tar.gz.enc}"

if [[ -n "$PASS_FILE" ]]; then
  if [[ ! -f "$PASS_FILE" ]]; then
    echo "[FAIL] Passphrase file not found: $PASS_FILE" >&2
    exit 1
  fi
  PASS="$(tr -d '\r\n' < "$PASS_FILE")"
else
  read -rs -p "Enter backup encryption passphrase: " PASS; echo
  read -rs -p "Confirm backup encryption passphrase: " PASS2; echo
  if [[ "$PASS" != "$PASS2" ]]; then
    echo "[FAIL] Passphrases do not match." >&2
    exit 1
  fi
  unset PASS2
fi

if [[ ${#PASS} -lt 8 ]]; then
  echo "[FAIL] Passphrase must be at least 8 characters long." >&2
  exit 1
fi

STAGING="$(mktemp -d)"
cleanup() {
  rm -rf "$STAGING"
  unset PASS 2>/dev/null || true
}
trap cleanup EXIT

mkdir -p "$STAGING/secrets" "$STAGING/config" "$STAGING/db" "$STAGING/arena" "$STAGING/models" "$STAGING/postgres"

echo "[INFO] Collecting secrets, configs, winner state, rollback backups, models, and databases..."

# 1. Secrets
for f in binance_demo.env binance_live.env arena_db.env; do
  if [[ -f "$SECRETS_DIR/$f" ]]; then
    cp -a "$SECRETS_DIR/$f" "$STAGING/secrets/$f"
  fi
done
if [[ -f "$FREQTRADE_DIR/pg_credentials.env" ]]; then
  cp -a "$FREQTRADE_DIR/pg_credentials.env" "$STAGING/secrets/pg_credentials.env"
fi

# 2. Freqtrade runtime configs & SQLite trade databases
for f in config_arena_futures.json config_arena_live.json config_arena_local_demo.json; do
  if [[ -f "$FREQTRADE_DIR/user_data/$f" ]]; then
    cp -a "$FREQTRADE_DIR/user_data/$f" "$STAGING/config/$f"
  fi
done
shopt -s nullglob
for db in "$FREQTRADE_DIR/user_data/"*.sqlite*; do
  cp -a "$db" "$STAGING/db/"
done

if [[ -f "$HOME/.local/share/freqai-arena/trading_mode.json" ]]; then
  mkdir -p "$STAGING/state"
  cp -a "$HOME/.local/share/freqai-arena/trading_mode.json" "$STAGING/state/trading_mode.json"
fi

# 3. Active winner state, rollback state files, and weekly results_auto
for wf in "$FREQTRADE_DIR/arena/active_winner_futures.json"* "$FREQTRADE_DIR/arena/active_winner.json"*; do
  if [[ -f "$wf" ]]; then
    cp -a "$wf" "$STAGING/arena/"
  fi
done
if [[ -d "$FREQTRADE_DIR/arena/results_auto" ]]; then
  cp -a "$FREQTRADE_DIR/arena/results_auto" "$STAGING/arena/"
fi

# 4. All trained Arena winner models (any ft20_* directory, including ft20_s03_catboost and ft20_winners)
for mdir in "$FREQTRADE_DIR/user_data/models/ft20_"*; do
  if [[ -d "$mdir" ]]; then
    cp -a "$mdir" "$STAGING/models/"
  fi
done
shopt -u nullglob

# 5. PostgreSQL dumps (freqai_arena & freqai_hub)
dump_pg() {
  local label="$1" host="$2" port="$3" db="$4" user="$5" pass="$6" out="$7"
  if ! command -v pg_dump >/dev/null 2>&1; then
    echo "[WARN] pg_dump not found; skipping $label dump."
    return 0
  fi
  if PGPASSWORD="$pass" pg_dump -h "$host" -p "$port" -U "$user" -d "$db" -Fc -f "$out" 2>/dev/null; then
    echo "[OK]   PostgreSQL dump created: $label ($db)"
  else
    echo "[WARN] Could not dump PostgreSQL database $label ($db) — skipping."
    rm -f "$out"
  fi
}

if [[ "$SKIP_PG" -eq 0 ]]; then
  if [[ -f "$SECRETS_DIR/arena_db.env" ]]; then
    (
      set -a
      # shellcheck disable=SC1090
      source "$SECRETS_DIR/arena_db.env"
      set +a
      dump_pg "freqai_arena" "${ARENA_DB_HOST:-127.0.0.1}" "${ARENA_DB_PORT:-5432}" "${ARENA_DB_NAME:-freqai_arena}" "${ARENA_DB_USER:-arena_worker}" "${ARENA_DB_PASS:-}" "$STAGING/postgres/freqai_arena.dump"
    )
  fi
  if [[ -f "$FREQTRADE_DIR/pg_credentials.env" ]]; then
    (
      set -a
      # shellcheck disable=SC1090
      source "$FREQTRADE_DIR/pg_credentials.env"
      set +a
      dump_pg "freqai_hub" "${PGHOST:-127.0.0.1}" "${PGPORT:-5432}" "${PGDATABASE:-freqai_hub}" "${PGUSER:-freqai}" "${PGPASSWORD:-}" "$STAGING/postgres/freqai_hub.dump"
    )
  fi
fi

# Manifest (non-secret metadata)
cat > "$STAGING/manifest.txt" <<MANIFEST
created_at=$(date -Iseconds)
schema_version=2
MANIFEST

mkdir -p "$(dirname "$OUT_FILE")"
umask 077
tar -C "$STAGING" -czf - . | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass "pass:$PASS" -out "$OUT_FILE"
chmod 600 "$OUT_FILE"

SIZE="$(du -h "$OUT_FILE" | cut -f1)"
echo ""
echo "[OK]   Encrypted backup written to: $OUT_FILE ($SIZE, mode 0600)"
echo "[INFO] Copy this file to an offline USB drive or secure storage. NEVER commit it to GitHub."
