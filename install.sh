#!/usr/bin/env bash
# FreqAI Arena — One-Click Disaster-Recovery Installer for Ubuntu Desktop
# Idempotent, resumable, plain English output, no hardcoded user/host/LAN IP.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
SECRETS_DIR="${SECRETS_DIR:-$HOME/.config/freqai-secrets}"
STATE_DIR="${STATE_DIR:-$HOME/.local/share/freqai-arena}"
STATE_FILE="$STATE_DIR/install.state"
LOG_FILE="$STATE_DIR/install.log"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"

NON_INTERACTIVE=0
SKIP_APT=0
SKIP_TAILSCALE=0
SKIP_LINGER=0
SKIP_SYSTEMD=0
SKIP_WEBUI=0
SKIP_BOOTSTRAP=0
BOOTSTRAP_DAYS=450
CONFIRM_OLD_OFF=0
RESTORE_FILE=""
RESTORE_PASS_FILE=""
DEMO_KEY_FILE=""
LIVE_KEY_FILE=""
MODE_LOCAL=0
MODE_BINANCE=0
MODE_LIVE=0
CHANGE_MODE=0
DRY_RUN_WALLET=5000
PG_HOST="127.0.0.1"
PG_PORT="5432"
STOP_AFTER=""

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options]

Options:
  --restore FILE             Restore from an encrypted .tar.gz.enc backup
  --passphrase-file FILE     Passphrase file for --restore (non-interactive)
  --demo-key-file FILE       File with FREQTRADE__EXCHANGE__KEY / SECRET (non-interactive)
  --live-key-file FILE       File with live API key/secret (non-interactive; requires --live)
  --local-demo               Non-interactive: local dry-run demo (default if no mode flag)
  --binance-demo             Non-interactive: Binance demo
  --live                     Non-interactive: LIVE trading (never selected without this flag)
  --dry-run-wallet N         Local demo simulated USDC balance (default: 5000)
  --change-mode              Change the remembered trading mode
  --confirm-old-server-off   Confirm old server is turned off before starting a keyed bot
  --non-interactive          Run without interactive prompts
  --freqtrade-dir DIR        Target Freqtrade directory (default: ~/freqtrade)
  --secrets-dir DIR          Target secrets directory (default: ~/.config/freqai-secrets)
  --pg-host HOST             PostgreSQL host (default: 127.0.0.1)
  --pg-port PORT             PostgreSQL port (default: 5432)
  --bootstrap-days N         History days to download on fresh install (default: 450)
  --skip-bootstrap           Skip automatic Binance public data download & model training
  --skip-apt                 Skip apt-get system package install
  --skip-tailscale           Skip Tailscale install check
  --skip-linger              Skip loginctl enable-linger
  --skip-systemd             Skip live systemctl --user start/enable calls
  --skip-webui               Skip WebUI HTTP check in final verification
  --stop-after STEP          Stop after named step (for resume testing)
  -h, --help                 Show this help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --restore) RESTORE_FILE="$2"; shift 2 ;;
    --passphrase-file) RESTORE_PASS_FILE="$2"; shift 2 ;;
    --demo-key-file) DEMO_KEY_FILE="$2"; shift 2 ;;
    --live-key-file) LIVE_KEY_FILE="$2"; shift 2 ;;
    --local-demo) MODE_LOCAL=1; shift ;;
    --binance-demo) MODE_BINANCE=1; shift ;;
    --live) MODE_LIVE=1; shift ;;
    --dry-run-wallet) DRY_RUN_WALLET="$2"; shift 2 ;;
    --change-mode) CHANGE_MODE=1; shift ;;
    --confirm-old-server-off) CONFIRM_OLD_OFF=1; shift ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    --freqtrade-dir) FREQTRADE_DIR="$2"; shift 2 ;;
    --secrets-dir) SECRETS_DIR="$2"; shift 2 ;;
    --pg-host) PG_HOST="$2"; shift 2 ;;
    --pg-port) PG_PORT="$2"; shift 2 ;;
    --bootstrap-days) BOOTSTRAP_DAYS="$2"; shift 2 ;;
    --skip-bootstrap) SKIP_BOOTSTRAP=1; shift ;;
    --skip-apt) SKIP_APT=1; shift ;;
    --skip-tailscale) SKIP_TAILSCALE=1; shift ;;
    --skip-linger) SKIP_LINGER=1; shift ;;
    --skip-systemd) SKIP_SYSTEMD=1; shift ;;
    --skip-webui) SKIP_WEBUI=1; shift ;;
    --stop-after) STOP_AFTER="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[FAIL] Unknown option: $1" >&2; exit 1 ;;
  esac
done

mkdir -p "$STATE_DIR"
touch "$STATE_FILE" "$LOG_FILE"
exec > >(tee -a "$LOG_FILE") 2>&1

step_done() { grep -qx "$1" "$STATE_FILE" 2>/dev/null; }
mark_done() {
  if ! step_done "$1"; then
    echo "$1" >> "$STATE_FILE"
  fi
  if [[ -n "$STOP_AFTER" && "$STOP_AFTER" == "$1" ]]; then
    echo "[INFO] Stopping after step '$1' as requested (--stop-after)."
    exit 99
  fi
}

rand_hex() { openssl rand -hex "${1:-16}"; }

resolve_active_model_path() {
  "$FREQTRADE_DIR/.venv/bin/python" - <<'PY' 2>/dev/null || true
import json, os, pathlib
ft = pathlib.Path(os.environ["FREQTRADE_DIR"])
wp = ft / "arena" / "active_winner_futures.json"
if not wp.exists():
    print("")
    raise SystemExit(0)
w = json.loads(wp.read_text(encoding="utf-8"))
raw = w.get("model_path", "")
if not raw:
    p = ft / "user_data" / "models" / "ft20_s03_catboost" / "catboost_s03_be_trail.cbm"
else:
    p = pathlib.Path(raw)
    if not p.is_absolute():
        p = ft / p
    elif not p.exists() and "user_data/models/" in str(p):
        p = ft / "user_data" / "models" / str(p).split("user_data/models/", 1)[1]
print(str(p))
PY
}

echo "============================================================"
echo " FreqAI Arena — Disaster-Recovery Server Installer"
echo " Started: $(date -Iseconds)"
echo " Target:  $FREQTRADE_DIR"
echo " Log:     $LOG_FILE"
echo "============================================================"

# ------------------------------------------------------------------
# STEP 1: PREFLIGHT CHECKS
# ------------------------------------------------------------------
echo ""
echo "--- Step 1/10: Preflight checks ---"
OS_NAME="$(grep -m1 PRETTY_NAME /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '"' || uname -s)"
FREE_GB="$(df -BG "$HOME" | awk 'NR==2 {gsub(/G/,"",$4); print $4}')"
RAM_MB="$(awk '/MemTotal/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 0)"
echo "[OK]   OS: $OS_NAME | RAM: ${RAM_MB} MB | Free disk: ${FREE_GB} GB"
if [[ "${FREE_GB:-0}" -lt 5 ]]; then
  echo "[WARN] Low free disk space (${FREE_GB} GB). Recommend at least 10 GB free."
fi
if [[ "${RAM_MB:-0}" -lt 2048 ]]; then
  echo "[WARN] Low RAM (${RAM_MB} MB). Recommend at least 4096 MB."
fi
if [[ "$SKIP_APT" -eq 0 ]] && command -v curl >/dev/null 2>&1; then
  if curl -fsS --max-time 5 https://pypi.org/ >/dev/null 2>&1; then
    echo "[OK]   Internet connectivity verified."
  else
    echo "[WARN] Could not reach pypi.org — offline install may fail if packages are missing."
  fi
fi

for cmd in git curl openssl psql pg_dump pg_restore tar python3.12; do
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "[OK]   Found: $cmd"
  else
    echo "[INFO] Missing (will install if enabled): $cmd"
  fi
done
mark_done "preflight"

# ------------------------------------------------------------------
# STEP 2: SYSTEM PACKAGES & TAILSCALE
# ------------------------------------------------------------------
echo ""
echo "--- Step 2/10: System packages ---"
if [[ "$SKIP_APT" -eq 1 ]]; then
  echo "[INFO] Skipping apt-get (--skip-apt)."
elif ! step_done "system_packages"; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "[INFO] Installing required Ubuntu packages via apt-get..."
    sudo apt-get update -y
    sudo apt-get install -y --no-install-recommends \
      python3.12 python3.12-venv python3.12-dev build-essential \
      libpq-dev libgomp1 postgresql postgresql-client \
      git curl ca-certificates openssl tar xz-utils jq
    echo "[OK]   System packages installed."
  else
    echo "[WARN] apt-get not found; ensure Python 3.12, PostgreSQL, openssl, and git are installed."
  fi
  if [[ "$SKIP_TAILSCALE" -eq 0 ]] && ! command -v tailscale >/dev/null 2>&1; then
    echo "[INFO] Installing Tailscale..."
    curl -fsSL https://tailscale.com/install.sh | sudo sh || echo "[WARN] Tailscale install failed; you can install it manually later."
  fi
  mark_done "system_packages"
else
  echo "[OK]   System packages step already completed (resuming)."
fi

# ------------------------------------------------------------------
# STEP 3: PYTHON 3.12 VENV & PINNED PACKAGES
# ------------------------------------------------------------------
echo ""
echo "--- Step 3/10: Python 3.12 venv & pinned packages ---"
mkdir -p "$FREQTRADE_DIR"
PY_BIN="$(command -v python3.12 || command -v python3)"
if ! step_done "python_venv" || [[ ! -x "$FREQTRADE_DIR/.venv/bin/python" ]]; then
  if [[ ! -x "$FREQTRADE_DIR/.venv/bin/python" ]]; then
    echo "[INFO] Creating Python virtual environment at $FREQTRADE_DIR/.venv using $PY_BIN..."
    "$PY_BIN" -m venv "$FREQTRADE_DIR/.venv"
  fi
  echo "[INFO] Installing pinned Python dependencies from requirements-lock.txt..."
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$FREQTRADE_DIR/.venv/bin/python" -r "$REPO_DIR/requirements-lock.txt"
  else
    "$FREQTRADE_DIR/.venv/bin/pip" install --upgrade pip wheel
    "$FREQTRADE_DIR/.venv/bin/pip" install -r "$REPO_DIR/requirements-lock.txt"
  fi
  echo "[OK]   Python virtual environment ready."
  mark_done "python_venv"
else
  echo "[OK]   Python venv already installed (resuming)."
fi

# ------------------------------------------------------------------
# STEP 4: DEPLOY CODE, 12 STRATEGIES, ARENA, SCRIPTS & DASHBOARD
# ------------------------------------------------------------------
echo ""
echo "--- Step 4/10: Deploying FreqAI Arena code & all 12 strategies ---"
mkdir -p "$FREQTRADE_DIR/arena/futures_top20/data" \
         "$FREQTRADE_DIR/arena/code_cache" \
         "$FREQTRADE_DIR/arena/results_auto" \
         "$FREQTRADE_DIR/user_data/strategies/legacy" \
         "$FREQTRADE_DIR/user_data/models/ft20_s03_catboost" \
         "$FREQTRADE_DIR/user_data/models/ft20_winners" \
         "$FREQTRADE_DIR/scripts" \
         "$FREQTRADE_DIR/patches" \
         "$SECRETS_DIR" \
         "$HOME/.local/bin"

cp -a "$REPO_DIR/arena/." "$FREQTRADE_DIR/arena/"
cp -a "$REPO_DIR/strategies/GrokArenaFuturesGenericV1.py" "$FREQTRADE_DIR/user_data/strategies/"
cp -a "$REPO_DIR/strategies/legacy/." "$FREQTRADE_DIR/user_data/strategies/legacy/"
cp -a "$REPO_DIR/scripts/ai_api_gateway.py" "$FREQTRADE_DIR/ai_api_gateway.py"
cp -a "$REPO_DIR/scripts/db_logger.py" "$FREQTRADE_DIR/db_logger.py"
cp -a "$REPO_DIR/dashboard/ftdash_arena.py" "$FREQTRADE_DIR/ftdash_arena.py"
cp -a "$REPO_DIR/dashboard/ftdash_rsi.py" "$FREQTRADE_DIR/ftdash_rsi.py"
cp -a "$REPO_DIR/dashboard/ftdash-arena.sh" "$HOME/.local/bin/ftdash-arena"
cp -a "$REPO_DIR/dashboard/ftdash-rsi.sh" "$HOME/.local/bin/ftdash-rsi"
cp -a "$REPO_DIR/scripts/trading_mode.py" "$FREQTRADE_DIR/trading_mode.py"
cp -a "$REPO_DIR/scripts/run_arena_bot.sh" "$FREQTRADE_DIR/run_arena_bot.sh"
cp -a "$REPO_DIR/scripts/validate_exchange_keys.py" "$FREQTRADE_DIR/validate_exchange_keys.py"
cp -a "$REPO_DIR/scripts/trade_sound.py" "$FREQTRADE_DIR/trade_sound.py"
cp -a "$REPO_DIR/patches/." "$FREQTRADE_DIR/patches/"
chmod +x "$FREQTRADE_DIR/run_arena_bot.sh" "$FREQTRADE_DIR/trade_sound.py" "$FREQTRADE_DIR/ftdash_rsi.py"
chmod +x "$HOME/.local/bin/ftdash-arena" "$HOME/.local/bin/ftdash-rsi" \
         "$FREQTRADE_DIR/ai_api_gateway.py" \
         "$FREQTRADE_DIR/db_logger.py" \
         "$FREQTRADE_DIR/arena/weekly_arena_retest.py" \
         "$FREQTRADE_DIR/arena/switch_demo_winner.py" \
         "$FREQTRADE_DIR/arena/verify_ft20_parity.py" \
         "$FREQTRADE_DIR/arena/train_ft20_winner.py" \
         "$FREQTRADE_DIR/arena/futures_top20/download_fapi_1m.py"

# Do not activate the shipped winner. The initial Arena test selects the first winner.
echo "[OK]   Code, all 12 strategies, GrokArenaFuturesGenericV1, weekly retest, API gateway, and dashboard deployed."
mark_done "deploy_code"

# ------------------------------------------------------------------
# STEP 5: BACKUP RESTORE OR FRESH CREDENTIALS
# ------------------------------------------------------------------
echo ""
echo "--- Step 5/10: Secrets, configs & optional backup restore ---"
if [[ -z "$RESTORE_FILE" && "$NON_INTERACTIVE" -eq 0 && ! -f "$SECRETS_DIR/binance_demo.env" ]]; then
  read -r -p "Do you have an encrypted backup (.tar.gz.enc) to restore? Enter path or press Enter to skip: " RESTORE_FILE || true
fi

RESTORED_FROM_BACKUP=0
if [[ -n "$RESTORE_FILE" ]]; then
  echo "[INFO] Restoring files & secrets from backup: $RESTORE_FILE"
  RESTORE_ARGS=(--freqtrade-dir "$FREQTRADE_DIR" --secrets-dir "$SECRETS_DIR" --skip-pg)
  [[ -n "$RESTORE_PASS_FILE" ]] && RESTORE_ARGS+=(--passphrase-file "$RESTORE_PASS_FILE")
  "$REPO_DIR/scripts/restore.sh" "$RESTORE_FILE" "${RESTORE_ARGS[@]}"
  RESTORED_FROM_BACKUP=1
fi

# Generate fresh PostgreSQL credentials if not restored
if [[ ! -f "$SECRETS_DIR/arena_db.env" ]]; then
  ARENA_PASS="$(rand_hex 20)"
  umask 077
  cat > "$SECRETS_DIR/arena_db.env" <<ENV
ARENA_DB_HOST=$PG_HOST
ARENA_DB_HOST_FALLBACK=
ARENA_DB_PORT=$PG_PORT
ARENA_DB_NAME=freqai_arena
ARENA_DB_USER=arena_worker
ARENA_DB_PASS=$ARENA_PASS
ENV
  chmod 600 "$SECRETS_DIR/arena_db.env"
  unset ARENA_PASS
  echo "[OK]   Generated fresh local PostgreSQL credentials: arena_db.env (0600)."
fi

if [[ ! -f "$FREQTRADE_DIR/pg_credentials.env" ]]; then
  HUB_PASS="$(rand_hex 20)"
  umask 077
  cat > "$FREQTRADE_DIR/pg_credentials.env" <<ENV
PGHOST=$PG_HOST
PGPORT=$PG_PORT
PGDATABASE=freqai_hub
PGUSER=freqai
PGPASSWORD=$HUB_PASS
ENV
  chmod 600 "$FREQTRADE_DIR/pg_credentials.env"
  unset HUB_PASS
  echo "[OK]   Generated fresh local hub PostgreSQL credentials: pg_credentials.env (0600)."
fi

# Trading mode, keys, and YES confirmation are asked up front, before the long Arena test.
SETUP_ARGS=()
[[ "$NON_INTERACTIVE" -eq 1 ]] && SETUP_ARGS+=(--non-interactive)
[[ "$CHANGE_MODE" -eq 1 ]] && SETUP_ARGS+=(--change-mode)
[[ "$MODE_LOCAL" -eq 1 ]] && SETUP_ARGS+=(--local-demo)
[[ "$MODE_BINANCE" -eq 1 ]] && SETUP_ARGS+=(--binance-demo)
[[ "$MODE_LIVE" -eq 1 ]] && SETUP_ARGS+=(--live)
[[ -n "$DEMO_KEY_FILE" ]] && SETUP_ARGS+=(--demo-key-file "$DEMO_KEY_FILE")
[[ -n "$LIVE_KEY_FILE" ]] && SETUP_ARGS+=(--live-key-file "$LIVE_KEY_FILE")
[[ "$CONFIRM_OLD_OFF" -eq 1 ]] && SETUP_ARGS+=(--confirm-old-server-off)
SETUP_ARGS+=(--dry-run-wallet "$DRY_RUN_WALLET")
if [[ "$RESTORED_FROM_BACKUP" -eq 1 ]]; then
  SETUP_ARGS+=(--restore-keep-demo-mode)
fi
echo "[INFO] Asking trading-mode questions before the long Arena test..."
if ! "$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/first_run_setup.py" "${SETUP_ARGS[@]}"; then
  echo "[FAIL] Trading-mode setup failed." >&2
  exit 1
fi
TRADING_MODE="$("$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("mode",""))' "$STATE_DIR/last_setup.json")"
CONFIRM_OLD_OFF_JSON="$("$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; print(1 if json.load(open(sys.argv[1])).get("confirm_old_off") else 0)' "$STATE_DIR/last_setup.json")"
if [[ "$CONFIRM_OLD_OFF_JSON" == "1" ]]; then
  CONFIRM_OLD_OFF=1
fi
echo "[OK]   Trading mode: $TRADING_MODE"
CREDIT_MODE_JSON="$("$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; print(1 if json.load(open(sys.argv[1])).get("credit_mode") else 0)' "$STATE_DIR/trading_mode.json" 2>/dev/null || echo 0)"
SOUND_ENABLED_JSON="$("$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; print(1 if json.load(open(sys.argv[1])).get("sound_enabled") else 0)' "$STATE_DIR/trading_mode.json" 2>/dev/null || echo 0)"
if [[ "$TRADING_MODE" == "live" && "$CREDIT_MODE_JSON" == "1" ]]; then
  echo "[OK]   Credits Trading Mode: cross margin, proxy_coin BNFCR, stake currency USDC."
  "$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/trading_mode.py" bnfcr-fix --enable >/dev/null
  echo "[OK]   Installed the BNFCR balance fix in the bot virtual environment."
else
  "$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/trading_mode.py" bnfcr-fix --disable >/dev/null || true
  if [[ "$TRADING_MODE" == "live" ]]; then
    echo "[OK]   Single-asset account: isolated margin."
  else
    echo "[OK]   Demo mode: isolated margin."
  fi
fi
mark_done "secrets_and_configs"

if [[ "$CHANGE_MODE" -eq 1 && -f "$STATE_DIR/.installed" ]]; then
  echo "[INFO] Mode change requested on an already installed machine."
  if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    systemctl --user disable --now freqtrade-arena.service 2>/dev/null || true
    systemctl --user disable --now freqtrade-arena-live.service 2>/dev/null || true
    if [[ -f "$FREQTRADE_DIR/arena/active_winner_futures.json" ]]; then
      if [[ "$TRADING_MODE" == "local_demo" || "$CONFIRM_OLD_OFF" -eq 1 ]]; then
        systemctl --user enable --now freqtrade-arena.service
        if [[ "$TRADING_MODE" == "live" ]]; then
          "$FREQTRADE_DIR/.venv/bin/python" - <<PY
import json, os, pathlib
p = pathlib.Path("$STATE_DIR") / "trading_mode.json"
data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
data["mode"] = "live"
data["live_started_once"] = True
p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
        fi
        echo "[OK]   Bot restarted in mode $TRADING_MODE."
      else
        echo "[WARN] Bot left stopped because old server shutdown was not confirmed."
      fi
    fi
  fi
  echo "[OK]   Trading mode is now $TRADING_MODE. Databases stay separate per mode."
  exit 0
fi

# ------------------------------------------------------------------
# STEP 6: POSTGRESQL CONFIGURATION & SCHEMA
# ------------------------------------------------------------------
echo ""
echo "--- Step 6/10: PostgreSQL configuration & schemas ---"
configure_postgres() {
  local pg_conf
  pg_conf="$(find /etc/postgresql -name postgresql.conf 2>/dev/null | head -n1 || true)"
  if [[ -n "$pg_conf" ]] && command -v sudo >/dev/null 2>&1; then
    local pg_hba
    pg_hba="$(dirname "$pg_conf")/pg_hba.conf"
    if ! sudo grep -qE "^listen_addresses\s*=\s*'\*'" "$pg_conf" 2>/dev/null; then
      sudo sed -i "s|^#\?listen_addresses\s*=.*|listen_addresses = '*'|" "$pg_conf"
    fi
    for cidr in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10; do
      if ! sudo grep -q "$cidr" "$pg_hba" 2>/dev/null; then
        echo "host    freqai_arena    arena_worker    $cidr    scram-sha-256" | sudo tee -a "$pg_hba" >/dev/null
      fi
    done
    sudo systemctl enable --now postgresql 2>/dev/null || true
    sudo systemctl reload postgresql 2>/dev/null || sudo systemctl restart postgresql 2>/dev/null || true
  fi

  set -a
  # shellcheck disable=SC1090
  source "$SECRETS_DIR/arena_db.env"
  # shellcheck disable=SC1090
  source "$FREQTRADE_DIR/pg_credentials.env"
  set +a

  run_pg_admin() {
    if [[ "$PG_PORT" == "5432" ]] && id postgres >/dev/null 2>&1 && sudo -n -u postgres psql -c "SELECT 1" >/dev/null 2>&1; then
      sudo -u postgres psql -v ON_ERROR_STOP=1 "$@"
    else
      env -u PGUSER -u PGDATABASE -u PGPASSWORD psql -h "$PG_HOST" -p "$PG_PORT" -U "$(whoami)" -d postgres -v ON_ERROR_STOP=1 "$@"
    fi
  }

  run_pg_admin -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${ARENA_DB_USER}') THEN CREATE ROLE \"${ARENA_DB_USER}\" LOGIN PASSWORD '${ARENA_DB_PASS}'; ELSE ALTER ROLE \"${ARENA_DB_USER}\" WITH LOGIN PASSWORD '${ARENA_DB_PASS}'; END IF; END \$\$;"
  run_pg_admin -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${PGUSER}') THEN CREATE ROLE \"${PGUSER}\" LOGIN PASSWORD '${PGPASSWORD}'; ELSE ALTER ROLE \"${PGUSER}\" WITH LOGIN PASSWORD '${PGPASSWORD}'; END IF; END \$\$;"

  if ! run_pg_admin -Atc "SELECT 1 FROM pg_database WHERE datname='${ARENA_DB_NAME}'" | grep -q 1; then
    run_pg_admin -c "CREATE DATABASE \"${ARENA_DB_NAME}\" OWNER \"${ARENA_DB_USER}\";"
  fi
  if ! run_pg_admin -Atc "SELECT 1 FROM pg_database WHERE datname='${PGDATABASE}'" | grep -q 1; then
    run_pg_admin -c "CREATE DATABASE \"${PGDATABASE}\" OWNER \"${PGUSER}\";"
  fi

  PGPASSWORD="$ARENA_DB_PASS" psql -h "$PG_HOST" -p "$PG_PORT" -U "$ARENA_DB_USER" -d "$ARENA_DB_NAME" -v ON_ERROR_STOP=1 -f "$REPO_DIR/db/schema.sql" >/dev/null
  PGPASSWORD="$PGPASSWORD" psql -h "$PG_HOST" -p "$PG_PORT" -U "$PGUSER" -d "$PGDATABASE" -v ON_ERROR_STOP=1 -f "$REPO_DIR/db/schema_hub.sql" >/dev/null
  echo "[OK]   PostgreSQL roles, freqai_arena schema, and freqai_hub schema configured."

  if [[ "$RESTORED_FROM_BACKUP" -eq 1 && -n "$RESTORE_FILE" ]]; then
    RESTORE_ARGS=(--freqtrade-dir "$FREQTRADE_DIR" --secrets-dir "$SECRETS_DIR")
    [[ -n "$RESTORE_PASS_FILE" ]] && RESTORE_ARGS+=(--passphrase-file "$RESTORE_PASS_FILE")
    "$REPO_DIR/scripts/restore.sh" "$RESTORE_FILE" "${RESTORE_ARGS[@]}"
  fi
}

if ! step_done "postgres_ready"; then
  configure_postgres
  mark_done "postgres_ready"
else
  echo "[OK]   PostgreSQL already configured (resuming)."
fi

# ------------------------------------------------------------------
# STEP 7: MARKET DATA & ACTIVE WINNER MODEL BOOTSTRAP
# ------------------------------------------------------------------
echo ""
echo "--- Step 7/10: Market data download ---"
ACTIVE_MODEL_PATH="$(resolve_active_model_path)"
DATA_DIR="$FREQTRADE_DIR/arena/futures_top20/data"

if [[ "$SKIP_BOOTSTRAP" -eq 1 ]]; then
  echo "[INFO] Skipping market data download (--skip-bootstrap)."
elif [[ ! -s "$DATA_DIR/features_1h.parquet" ]] || ! step_done "data_and_model_ready"; then
  echo "[INFO] Downloading top-20 Binance USD-M Futures history (${BOOTSTRAP_DAYS} days) from public endpoints..."
  "$FREQTRADE_DIR/.venv/bin/python" \
    "$FREQTRADE_DIR/arena/futures_top20/download_fapi_1m.py" \
    --out-dir "$DATA_DIR" \
    --days "$BOOTSTRAP_DAYS" \
    --build-features
  if [[ -s "$DATA_DIR/features_1h.parquet" ]]; then
    echo "[OK]   Market data is ready."
    mark_done "data_and_model_ready"
  else
    echo "[FAIL] Market data download did not produce features_1h.parquet." >&2
    exit 1
  fi
else
  echo "[OK]   Market data already present (resuming)."
fi

# ------------------------------------------------------------------
# STEP 8: SYSTEMD UNITS, LINGER & DESKTOP AUTOSTART / SHORTCUT
# ------------------------------------------------------------------
echo ""
echo "--- Step 8/10: Systemd units, linger & desktop shortcuts ---"
mkdir -p "$SYSTEMD_USER_DIR" "$HOME/.config/autostart"
cp -a "$REPO_DIR/systemd/." "$SYSTEMD_USER_DIR/"

TERM_CMD="x-terminal-emulator -e $HOME/.local/bin/ftdash-arena"
if command -v xfce4-terminal >/dev/null 2>&1; then
  TERM_CMD="xfce4-terminal --maximize --hide-menubar --title='FreqAI Arena Dashboard (:8080)' -e $HOME/.local/bin/ftdash-arena"
elif command -v gnome-terminal >/dev/null 2>&1; then
  TERM_CMD="gnome-terminal --maximize -- $HOME/.local/bin/ftdash-arena"
elif command -v konsole >/dev/null 2>&1; then
  TERM_CMD="konsole -e $HOME/.local/bin/ftdash-arena"
fi
sed "s|__TERM_CMD__|$TERM_CMD|g" "$REPO_DIR/dashboard/ftdash-arena.desktop.template" > "$HOME/.config/autostart/ftdash-arena.desktop"
chmod +x "$HOME/.config/autostart/ftdash-arena.desktop"

SCORE_TERM_CMD="x-terminal-emulator -e $HOME/.local/bin/ftdash-rsi"
if command -v xfce4-terminal >/dev/null 2>&1; then
  SCORE_TERM_CMD="xfce4-terminal --maximize --hide-menubar --title='FreqAI Arena Score Table' -e $HOME/.local/bin/ftdash-rsi"
elif command -v gnome-terminal >/dev/null 2>&1; then
  SCORE_TERM_CMD="gnome-terminal --maximize -- $HOME/.local/bin/ftdash-rsi"
elif command -v konsole >/dev/null 2>&1; then
  SCORE_TERM_CMD="konsole -e $HOME/.local/bin/ftdash-rsi"
fi
sed "s|__TERM_CMD__|$SCORE_TERM_CMD|g" "$REPO_DIR/dashboard/ftdash-rsi.desktop.template" > "$HOME/.config/autostart/ftdash-rsi.desktop"
chmod +x "$HOME/.config/autostart/ftdash-rsi.desktop"

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
mkdir -p "$DESKTOP_DIR"
"$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/write_desktop_shortcut.py" --repo-dir "$REPO_DIR" --desktop-dir "$DESKTOP_DIR"
cp -a "$HOME/.config/autostart/ftdash-rsi.desktop" "$DESKTOP_DIR/FreqAI-Arena-Score-Table.desktop"
chmod +x "$DESKTOP_DIR/FreqAI-Arena-Score-Table.desktop"
echo "[OK]   Installed Desktop shortcut: $DESKTOP_DIR/Start-FreqAI-Arena.desktop"
echo "[OK]   Installed score table shortcut: $DESKTOP_DIR/FreqAI-Arena-Score-Table.desktop"

if [[ "$SKIP_LINGER" -eq 0 ]] && command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER" 2>/dev/null || echo "[WARN] Could not enable linger automatically; run: sudo loginctl enable-linger $USER"
fi

if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  systemctl --user daemon-reload
  # Legacy live unit stays unused so only one bot can run.
  systemctl --user disable --now freqtrade-arena-live.service 2>/dev/null || true
  systemctl --user disable --now freqtrade-arena.service 2>/dev/null || true
  # Enable non-trading core services and timers (including weekly Arena retest)
  for s in freqai-arena-coordinator.service arena-orchestrator.service arena-worker.service freqai-ai-api.service; do
    systemctl --user enable --now "$s"
  done
  for t in bnb-fee-keeper.timer freqtrade-arena-weekly.timer freqtrade-ft20-retrain.timer freqtrade-snapshot.timer; do
    systemctl --user enable --now "$t"
  done
  if [[ "${SOUND_ENABLED_JSON:-0}" == "1" ]]; then
    systemctl --user enable --now freqtrade-arena-sound.service
    echo "[OK]   Optional open/close sounds enabled at 20% volume."
  else
    systemctl --user disable --now freqtrade-arena-sound.service 2>/dev/null || true
    echo "[INFO] Open/close sounds are off. Enable them later by re-running setup and answering yes."
  fi
  echo "[OK]   Enabled core services & timers (including Sunday 23:00 weekly Arena retest). The trading bot stays stopped until the initial Arena test selects a winner."
else
  echo "[INFO] Skipping live systemctl --user calls (--skip-systemd or no user bus)."
fi
mark_done "systemd_and_desktop"

# ------------------------------------------------------------------
# STEP 9: INITIAL ARENA TEST, WINNER TRAIN, THEN START THE CHOSEN BOT
# ------------------------------------------------------------------
echo ""
echo "--- Step 9/10: Initial Arena test and bot start ---"
READY_TO_TRADE=0
INITIAL_OK=0
if [[ -f "$STATE_DIR/initial_arena.json" ]]; then
  INIT_STATUS="$("$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$STATE_DIR/initial_arena.json" 2>/dev/null || true)"
  if [[ "$INIT_STATUS" == "ok" && -f "$FREQTRADE_DIR/arena/active_winner_futures.json" ]]; then
    INITIAL_OK=1
    echo "[OK]   Initial Arena test already succeeded; not repeating."
  fi
fi

# If a restore left open positions, manage their exits during the test with no new entries.
OPEN_N=0
if [[ -x "$FREQTRADE_DIR/.venv/bin/python" ]]; then
  OPEN_N="$("$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/trading_mode.py" open-trades | "$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; d=json.load(sys.stdin); print(sum(int(v) for v in (d.get("all") or {}).values()))' 2>/dev/null || echo 0)"
fi
if [[ "${OPEN_N:-0}" -gt 0 ]]; then
  echo "[INFO] Restored database has $OPEN_N open position(s). New entries stay blocked during the Arena test."
  touch "$STATE_DIR/block_new_entries"
  if [[ "$TRADING_MODE" == "local_demo" || "$CONFIRM_OLD_OFF" -eq 1 ]]; then
    echo "[INFO] Starting the bot in exit-only mode so restored positions keep their own exit rules."
    if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
      systemctl --user enable --now freqtrade-arena.service || true
    fi
  else
    echo "[WARN] The bot was not started because YES was not confirmed. Open positions are not managed until YES is typed."
  fi
fi

if [[ "$INITIAL_OK" -eq 0 ]]; then
  if [[ "$SKIP_BOOTSTRAP" -eq 1 ]]; then
    echo "[WARN] Skipping initial Arena test because --skip-bootstrap was set. Trading will not start."
  else
    echo "[INFO] Running the fresh full Arena test (all 12 strategies, 6 models, 3 exits)."
    echo "[INFO] Estimate: about 30-40 minutes on a small 2-core server, plus earlier data download and later training."
    if ! "$FREQTRADE_DIR/.venv/bin/python" "$FREQTRADE_DIR/arena/weekly_arena_retest.py" --initial --skip-refresh; then
      echo "[FAIL] Initial Arena test failed, was incomplete, or no candidate qualified."
      echo "       Trading was NOT started and the shipped winner was NOT used."
      echo "       Re-run ./start.sh to resume or retry."
      if [[ "${OPEN_N:-0}" -gt 0 && ( "$TRADING_MODE" == "local_demo" || "$CONFIRM_OLD_OFF" -eq 1 ) ]]; then
        touch "$STATE_DIR/block_new_entries"
        echo "[WARN] Initial Arena test failed. The bot stays running with new entries blocked so restored open positions keep their exit management."
      else
        systemctl --user disable --now freqtrade-arena.service 2>/dev/null || true
        if [[ "${OPEN_N:-0}" -gt 0 ]]; then
          echo "[WARN] Initial Arena test failed. The bot was not started because YES was not confirmed."
        fi
      fi
      exit 1
    fi
    INITIAL_OK=1
  fi
fi

ACTIVE_MODEL_PATH="$(resolve_active_model_path)"
if [[ "$INITIAL_OK" -eq 1 && -n "$ACTIVE_MODEL_PATH" && -s "$ACTIVE_MODEL_PATH" && -s "$DATA_DIR/features_1h.parquet" ]]; then
  READY_TO_TRADE=1
fi

if [[ "$READY_TO_TRADE" -eq 1 ]]; then
  rm -f "$STATE_DIR/block_new_entries"
fi

if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  systemctl --user disable --now freqtrade-arena-live.service 2>/dev/null || true
  START_BOT=0
  if [[ "$READY_TO_TRADE" -eq 1 ]]; then
    if [[ "$TRADING_MODE" == "local_demo" || "$CONFIRM_OLD_OFF" -eq 1 ]]; then
      START_BOT=1
    fi
  fi
  if [[ "$START_BOT" -eq 1 ]]; then
    systemctl --user enable --now freqtrade-arena.service
    if [[ "$TRADING_MODE" == "live" ]]; then
      STATE_DIR="$STATE_DIR" "$FREQTRADE_DIR/.venv/bin/python" - <<PY
import json, os, pathlib
p = pathlib.Path(os.environ.get("STATE_DIR", str(pathlib.Path.home() / ".local/share/freqai-arena"))) / "trading_mode.json"
data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
data["mode"] = "live"
data["live_started_once"] = True
p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
    fi
    echo "[OK]   Bot enabled and started in mode $TRADING_MODE (freqtrade-arena.service on port 8080)."
  else
    systemctl --user disable --now freqtrade-arena.service 2>/dev/null || true
    if [[ "${OPEN_N:-0}" -gt 0 && "$READY_TO_TRADE" -eq 1 ]]; then
      echo "[WARN] New entries stay blocked and the bot stays stopped until YES is confirmed."
      touch "$STATE_DIR/block_new_entries"
    fi
    if [[ "$READY_TO_TRADE" -eq 0 ]]; then
      echo "[WARN] Bot was NOT started because the initial Arena test has not selected a winner."
    else
      echo "[WARN] Bot was NOT started because old server shutdown was not confirmed."
      echo "       Once the old server is off, run: ./start.sh"
    fi
  fi
fi
mark_done "demo_bot_guard"

# ------------------------------------------------------------------
# STEP 10: VERIFICATION
# ------------------------------------------------------------------
echo ""
echo "--- Step 10/10: Post-install verification ---"
touch "$STATE_DIR/.installed"
VERIFY_ARGS=(--freqtrade-dir "$FREQTRADE_DIR" --secrets-dir "$SECRETS_DIR")
[[ "$SKIP_SYSTEMD" -eq 1 ]] && VERIFY_ARGS+=(--skip-systemd)
[[ "$SKIP_WEBUI" -eq 1 ]] && VERIFY_ARGS+=(--skip-webui)
[[ "$SKIP_BOOTSTRAP" -eq 1 ]] && VERIFY_ARGS+=(--skip-data-model)
"$REPO_DIR/scripts/verify.sh" "${VERIFY_ARGS[@]}" || true

echo ""
echo "============================================================"
echo " Installation finished!"
echo " - Mode:         ${TRADING_MODE:-unset}"
echo " - WebUI:        http://localhost:8080"
echo " - Weekly test:  Every Sunday 23:00 (freqtrade-arena-weekly.timer)"
echo " - Change mode:  ./start.sh --change-mode"
echo " - Tailscale:    If not logged in yet, run: sudo tailscale up"
echo " - Re-check:     Right-click start.sh → Run as a Program, or run ./scripts/verify.sh"
echo "============================================================"
