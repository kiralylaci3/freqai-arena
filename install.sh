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
  --confirm-old-server-off   Confirm old server is turned off before starting demo bot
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
         "$SECRETS_DIR" \
         "$HOME/.local/bin"

cp -a "$REPO_DIR/arena/." "$FREQTRADE_DIR/arena/"
cp -a "$REPO_DIR/strategies/GrokArenaFuturesGenericV1.py" "$FREQTRADE_DIR/user_data/strategies/"
cp -a "$REPO_DIR/strategies/legacy/." "$FREQTRADE_DIR/user_data/strategies/legacy/"
cp -a "$REPO_DIR/scripts/ai_api_gateway.py" "$FREQTRADE_DIR/ai_api_gateway.py"
cp -a "$REPO_DIR/scripts/db_logger.py" "$FREQTRADE_DIR/db_logger.py"
cp -a "$REPO_DIR/dashboard/ftdash_arena.py" "$FREQTRADE_DIR/ftdash_arena.py"
cp -a "$REPO_DIR/dashboard/ftdash-arena.sh" "$HOME/.local/bin/ftdash-arena"
chmod +x "$HOME/.local/bin/ftdash-arena" \
         "$FREQTRADE_DIR/ai_api_gateway.py" \
         "$FREQTRADE_DIR/db_logger.py" \
         "$FREQTRADE_DIR/arena/weekly_arena_retest.py" \
         "$FREQTRADE_DIR/arena/switch_demo_winner.py" \
         "$FREQTRADE_DIR/arena/verify_ft20_parity.py" \
         "$FREQTRADE_DIR/arena/train_ft20_winner.py" \
         "$FREQTRADE_DIR/arena/futures_top20/download_fapi_1m.py"

if [[ ! -f "$FREQTRADE_DIR/arena/active_winner_futures.json" ]]; then
  cp "$REPO_DIR/results/active_winner_futures.json" "$FREQTRADE_DIR/arena/active_winner_futures.json"
fi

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

# Demo Binance API keys
if [[ ! -f "$SECRETS_DIR/binance_demo.env" ]]; then
  if [[ -n "$DEMO_KEY_FILE" && -f "$DEMO_KEY_FILE" ]]; then
    cp "$DEMO_KEY_FILE" "$SECRETS_DIR/binance_demo.env"
    chmod 600 "$SECRETS_DIR/binance_demo.env"
    echo "[OK]   Loaded Binance Demo API keys from file (0600)."
  elif [[ "$NON_INTERACTIVE" -eq 0 ]]; then
    echo "Enter your Binance DEMO API credentials (input is hidden):"
    read -rs -p "Binance DEMO API Key: " DKEY; echo
    read -rs -p "Binance DEMO API Secret: " DSEC; echo
    umask 077
    cat > "$SECRETS_DIR/binance_demo.env" <<ENV
FREQTRADE__EXCHANGE__KEY=$DKEY
FREQTRADE__EXCHANGE__SECRET=$DSEC
ENV
    chmod 600 "$SECRETS_DIR/binance_demo.env"
    unset DKEY DSEC
    echo "[OK]   Saved binance_demo.env (0600)."
  else
    umask 077
    cat > "$SECRETS_DIR/binance_demo.env" <<ENV
FREQTRADE__EXCHANGE__KEY=PLACEHOLDER_DEMO_KEY
FREQTRADE__EXCHANGE__SECRET=PLACEHOLDER_DEMO_SECRET
ENV
    chmod 600 "$SECRETS_DIR/binance_demo.env"
    echo "[WARN] Created placeholder binance_demo.env (non-interactive mode without --demo-key-file)."
  fi
fi

# Freqtrade demo config (port 8080) with freshly generated FreqUI password & JWT
if [[ ! -f "$FREQTRADE_DIR/user_data/config_arena_futures.json" ]]; then
  WEBUI_PASS="$(rand_hex 12)"
  JWT_SEC="$(rand_hex 32)"
  WS_TOK="$(rand_hex 24)"
  umask 077
  "$FREQTRADE_DIR/.venv/bin/python" - <<PY
import json, pathlib
cfg = json.loads(pathlib.Path("$REPO_DIR/config/config.example.json").read_text(encoding="utf-8"))
cfg.setdefault("api_server", {})
cfg["api_server"]["listen_port"] = 8080
cfg["api_server"]["username"] = "freqtrader"
cfg["api_server"]["password"] = "$WEBUI_PASS"
cfg["api_server"]["jwt_secret_key"] = "$JWT_SEC"
cfg["api_server"]["ws_token"] = "$WS_TOK"
out = pathlib.Path("$FREQTRADE_DIR/user_data/config_arena_futures.json")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
PY
  chmod 600 "$FREQTRADE_DIR/user_data/config_arena_futures.json"
  unset WEBUI_PASS JWT_SEC WS_TOK
  echo "[OK]   Created config_arena_futures.json on port 8080 with fresh local WebUI password (0600)."
fi
mark_done "secrets_and_configs"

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
echo "--- Step 7/10: Market data & active winner AI model bootstrap ---"
ACTIVE_MODEL_PATH="$(resolve_active_model_path)"
DATA_DIR="$FREQTRADE_DIR/arena/futures_top20/data"

if [[ "$SKIP_BOOTSTRAP" -eq 1 ]]; then
  echo "[INFO] Skipping market data download & model training (--skip-bootstrap)."
elif ! step_done "data_and_model_ready" || [[ -z "$ACTIVE_MODEL_PATH" || ! -s "$ACTIVE_MODEL_PATH" || ! -s "$DATA_DIR/features_1h.parquet" ]]; then
  if [[ -n "$ACTIVE_MODEL_PATH" && -s "$ACTIVE_MODEL_PATH" ]]; then
    echo "[INFO] Restored model found at $ACTIVE_MODEL_PATH. Syncing/refreshing top-20 Binance public market data..."
  else
    echo "[INFO] No trained model found (fresh install without backup)."
    echo "[INFO] Downloading top-20 Binance USD-M Futures history (${BOOTSTRAP_DAYS} days) from public endpoints..."
  fi

  "$FREQTRADE_DIR/.venv/bin/python" \
    "$FREQTRADE_DIR/arena/futures_top20/download_fapi_1m.py" \
    --out-dir "$DATA_DIR" \
    --days "$BOOTSTRAP_DAYS" \
    --build-features

  ACTIVE_MODEL_PATH="$(resolve_active_model_path)"
  if [[ -z "$ACTIVE_MODEL_PATH" || ! -s "$ACTIVE_MODEL_PATH" ]]; then
    echo "[INFO] Training active winner model from downloaded market data (purged, no leakage)..."
    "$FREQTRADE_DIR/.venv/bin/python" \
      "$FREQTRADE_DIR/arena/train_ft20_winner.py" \
      --no-sync \
      --winner-file "$FREQTRADE_DIR/arena/active_winner_futures.json"
    ACTIVE_MODEL_PATH="$(resolve_active_model_path)"
  fi

  if [[ -n "$ACTIVE_MODEL_PATH" && -s "$ACTIVE_MODEL_PATH" && -s "$DATA_DIR/features_1h.parquet" ]]; then
    echo "[OK]   Market data and trained winner model are ready: $ACTIVE_MODEL_PATH"
    mark_done "data_and_model_ready"
  else
    echo "[FAIL] Bootstrap did not produce both market data and trained model." >&2
    exit 1
  fi
else
  echo "[OK]   Market data and active winner model already present (resuming)."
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

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
mkdir -p "$DESKTOP_DIR"
sed "s|__REPO_DIR__|$REPO_DIR|g" "$REPO_DIR/Start-FreqAI-Arena.desktop" > "$DESKTOP_DIR/Start-FreqAI-Arena.desktop"
chmod +x "$DESKTOP_DIR/Start-FreqAI-Arena.desktop"
echo "[OK]   Installed Desktop shortcut: $DESKTOP_DIR/Start-FreqAI-Arena.desktop"

if [[ "$SKIP_LINGER" -eq 0 ]] && command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER" 2>/dev/null || echo "[WARN] Could not enable linger automatically; run: sudo loginctl enable-linger $USER"
fi

if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  systemctl --user daemon-reload
  # Explicitly keep live trading disabled and stopped (LIVE NEVER STARTS AUTOMATICALLY!)
  systemctl --user disable --now freqtrade-arena-live.service 2>/dev/null || true
  # Enable non-trading core services and timers (including weekly Arena retest)
  for s in freqai-arena-coordinator.service arena-orchestrator.service arena-worker.service freqai-ai-api.service; do
    systemctl --user enable --now "$s"
  done
  for t in bnb-fee-keeper.timer freqtrade-arena-weekly.timer freqtrade-ft20-retrain.timer freqtrade-snapshot.timer; do
    systemctl --user enable --now "$t"
  done
  echo "[OK]   Enabled core services & timers (including Sunday 23:00 weekly Arena retest). Live trading remains DISABLED and STOPPED."
else
  echo "[INFO] Skipping live systemctl --user calls (--skip-systemd or no user bus)."
fi
mark_done "systemd_and_desktop"

# ------------------------------------------------------------------
# STEP 9: DOUBLE-TRADING & MODEL/DATA GUARD BEFORE DEMO BOT START
# ------------------------------------------------------------------
echo ""
echo "--- Step 9/10: Safety confirmation before starting Demo Bot ---"
ACTIVE_MODEL_PATH="$(resolve_active_model_path)"
READY_TO_TRADE=1
if [[ -z "$ACTIVE_MODEL_PATH" || ! -s "$ACTIVE_MODEL_PATH" ]]; then
  echo "[WARN] Active winner model missing ($ACTIVE_MODEL_PATH). Demo bot will NOT be started."
  READY_TO_TRADE=0
fi
if [[ ! -s "$DATA_DIR/features_1h.parquet" ]]; then
  echo "[WARN] Market data missing ($DATA_DIR/features_1h.parquet). Demo bot will NOT be started."
  READY_TO_TRADE=0
fi

if [[ "$READY_TO_TRADE" -eq 1 && "$CONFIRM_OLD_OFF" -eq 0 && "$NON_INTERACTIVE" -eq 0 ]]; then
  echo "SAFETY CHECK: Two servers must NEVER trade the same Binance account at the same time."
  read -r -p "Type YES to confirm the old server is turned off (or press Enter to leave demo bot stopped): " ANS
  if [[ "$ANS" == "YES" ]]; then
    CONFIRM_OLD_OFF=1
  fi
fi

if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  if [[ "$READY_TO_TRADE" -eq 1 && "$CONFIRM_OLD_OFF" -eq 1 ]]; then
    systemctl --user enable --now freqtrade-arena.service
    echo "[OK]   Demo bot enabled and started (freqtrade-arena.service on port 8080)."
  else
    systemctl --user disable --now freqtrade-arena.service 2>/dev/null || true
    if [[ "$READY_TO_TRADE" -eq 0 ]]; then
      echo "[WARN] Demo bot was NOT started because required market data and/or trained model are missing."
    else
      echo "[WARN] Demo bot was NOT started because old server shutdown was not confirmed."
      echo "       Once the old server is off, run: systemctl --user enable --now freqtrade-arena.service"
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
echo " - Demo WebUI:   http://localhost:8080"
echo " - Weekly test:  Every Sunday 23:00 (freqtrade-arena-weekly.timer)"
echo " - Live bot:     OFF and DISABLED (by design)"
echo " - Tailscale:    If not logged in yet, run: sudo tailscale up"
echo " - Re-check:     Double-click Start-FreqAI-Arena on Desktop or run ./scripts/verify.sh"
echo "============================================================"
