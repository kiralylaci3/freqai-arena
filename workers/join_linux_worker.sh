#!/usr/bin/env bash
# FreqAI Arena — Join a Linux machine to distributed Arena load balancing
# Features: preflight, pinned auto-install of missing deps, automatic market data sync
#           with SHA-256 integrity check, checkpoint resume, verification.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKER_DIR="${WORKER_DIR:-$HOME/freqai-worker}"
STATE_FILE=""
COORDINATOR_HOST=""
COORDINATOR_FALLBACK=""
COORDINATOR_PORT="5432"
DB_NAME="freqai_arena"
DB_USER="arena_worker"
DB_PASS=""
PASS_FILE=""
WORKERS=2
PREFIX="$(hostname -s | tr '[:upper:]' '[:lower:]')"
NO_SYSTEMD=0
SKIP_DATA=0
DATA_DAYS=450
DATA_FROM_SSH=""

usage() {
  cat <<'USAGE'
Usage:
  ./workers/join_linux_worker.sh --host <SERVER_IP_OR_HOST> [options]

Options:
  --host HOST                Coordinator server LAN or Tailscale IP / hostname
  --fallback HOST            Fallback address (e.g. Tailscale IP if primary is LAN)
  --port PORT                PostgreSQL port (default: 5432)
  --db-name NAME             Database name (default: freqai_arena)
  --db-user USER             Database user (default: arena_worker)
  --pass-file FILE           Read ARENA_DB_PASS from a file (non-interactive)
  --workers N                Number of parallel worker processes (default: 2)
  --prefix NAME              Worker ID prefix (default: hostname)
  --worker-dir DIR           Install directory (default: ~/freqai-worker)
  --data-days N              Days of Binance public history to sync (default: 450)
  --data-from-ssh SRC        Optional: sync data from coordinator via rsync/scp (e.g. user@host:~/freqtrade/arena/futures_top20/data)
  --skip-data                Skip local market data sync (eval-only worker reading blobs from PostgreSQL)
  --no-systemd               Skip systemd --user service setup
  -h, --help                 Show this help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) COORDINATOR_HOST="$2"; shift 2 ;;
    --fallback) COORDINATOR_FALLBACK="$2"; shift 2 ;;
    --port) COORDINATOR_PORT="$2"; shift 2 ;;
    --db-name) DB_NAME="$2"; shift 2 ;;
    --db-user) DB_USER="$2"; shift 2 ;;
    --pass-file) PASS_FILE="$2"; shift 2 ;;
    --workers) WORKERS="$2"; shift 2 ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --worker-dir) WORKER_DIR="$2"; shift 2 ;;
    --data-days) DATA_DAYS="$2"; shift 2 ;;
    --data-from-ssh) DATA_FROM_SSH="$2"; shift 2 ;;
    --skip-data) SKIP_DATA=1; shift ;;
    --no-systemd) NO_SYSTEMD=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[FAIL] Unknown option: $1" >&2; exit 1 ;;
  esac
done

mkdir -p "$WORKER_DIR"
STATE_FILE="$WORKER_DIR/.install.state"
step_done() { [[ -f "$STATE_FILE" ]] && grep -qx "$1" "$STATE_FILE"; }
mark_done() {
  if ! step_done "$1"; then
    echo "$1" >> "$STATE_FILE"
  fi
}

echo "=== FreqAI Arena — Linux Worker Setup ==="

# 1. Preflight checks
echo "--- Step 1: Preflight checks ---"
ARCH="$(uname -m)"
RAM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
DISK_MB="$(df -m "$HOME" | awk 'NR==2 {print $4}')"
echo "[OK]   OS: $(grep -m1 PRETTY_NAME /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '"' || uname -s) ($ARCH)"
if [[ "$RAM_MB" -ge 1500 ]]; then
  echo "[OK]   RAM: ${RAM_MB} MB"
else
  echo "[WARN] Low RAM: ${RAM_MB} MB (recommend >= 2048 MB; consider --workers 1)"
fi
if [[ "$DISK_MB" -ge 2048 ]]; then
  echo "[OK]   Free disk space: ${DISK_MB} MB"
else
  echo "[FAIL] Low free disk space: ${DISK_MB} MB (need at least 2048 MB)" >&2
  exit 1
fi

if [[ -z "$COORDINATOR_HOST" ]]; then
  read -r -p "Coordinator server LAN or Tailscale IP/hostname: " COORDINATOR_HOST
fi
if [[ -z "$COORDINATOR_HOST" ]]; then
  echo "[FAIL] Coordinator host is required." >&2; exit 1
fi
if [[ -n "$PASS_FILE" && -f "$PASS_FILE" ]]; then
  DB_PASS="$(tr -d '\r\n' < "$PASS_FILE")"
elif [[ ! -f "$WORKER_DIR/arena_db.env" ]]; then
  read -rs -p "Database password (ARENA_DB_PASS from server): " DB_PASS; echo
fi

# Always refresh the worker program so an already joined machine gets extract-job protection.
mkdir -p "$WORKER_DIR/futures_top20/data" "$WORKER_DIR/code_cache"
cp "$REPO_DIR/arena/arena_auto_worker.py" "$WORKER_DIR/arena_auto_worker.py"
cp "$REPO_DIR/arena/arena_data_guard.py" "$WORKER_DIR/arena_data_guard.py"
chmod +x "$WORKER_DIR/arena_auto_worker.py"

# 2. Copy worker scripts & configure arena_db.env
if ! step_done "files_configured" || [[ ! -f "$WORKER_DIR/arena_db.env" ]]; then
  mkdir -p "$WORKER_DIR/futures_top20/data" "$WORKER_DIR/code_cache"
  cp "$REPO_DIR/arena/arena_auto_worker.py" "$WORKER_DIR/arena_auto_worker.py"
  cp "$REPO_DIR/arena/arena_data_guard.py" "$WORKER_DIR/arena_data_guard.py"
  cp "$REPO_DIR/workers/arena_worker_supervisor.py" "$WORKER_DIR/arena_worker_supervisor.py"
  cp "$REPO_DIR/arena/train_ft20_winner.py" "$WORKER_DIR/train_ft20_winner.py"
  cp "$REPO_DIR/arena/futures_top20/ft20_core.py" "$WORKER_DIR/futures_top20/ft20_core.py"
  cp "$REPO_DIR/arena/futures_top20/download_fapi_1m.py" "$WORKER_DIR/futures_top20/download_fapi_1m.py"
  cp "$REPO_DIR/requirements-worker.txt" "$WORKER_DIR/requirements-worker.txt"
  chmod +x "$WORKER_DIR/arena_auto_worker.py" "$WORKER_DIR/arena_worker_supervisor.py" "$WORKER_DIR/futures_top20/download_fapi_1m.py"

  if [[ -n "$DB_PASS" ]]; then
    umask 077
    cat > "$WORKER_DIR/arena_db.env" <<ENV
ARENA_DB_HOST=${COORDINATOR_HOST}
ARENA_DB_HOST_FALLBACK=${COORDINATOR_FALLBACK}
ARENA_DB_PORT=${COORDINATOR_PORT}
ARENA_DB_NAME=${DB_NAME}
ARENA_DB_USER=${DB_USER}
ARENA_DB_PASS=${DB_PASS}
ENV
    chmod 600 "$WORKER_DIR/arena_db.env"
    unset DB_PASS
  fi
  mark_done "files_configured"
  echo "[OK]   Worker scripts and arena_db.env configured."
else
  echo "[OK]   Worker scripts already configured (resuming)."
fi

# 3. Install missing Python 3.12 venv & pinned worker dependencies
if ! step_done "venv_ready" || [[ ! -x "$WORKER_DIR/.venv/bin/python" ]]; then
  export PATH="$HOME/.local/bin:$PATH"
  if ! command -v uv >/dev/null 2>&1; then
    echo "[INFO] Installing uv package manager..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  if command -v uv >/dev/null 2>&1; then
    [[ -x "$WORKER_DIR/.venv/bin/python" ]] || uv venv --python 3.12 "$WORKER_DIR/.venv"
    uv pip install --python "$WORKER_DIR/.venv/bin/python" -r "$WORKER_DIR/requirements-worker.txt"
  else
    [[ -x "$WORKER_DIR/.venv/bin/python" ]] || python3 -m venv "$WORKER_DIR/.venv"
    "$WORKER_DIR/.venv/bin/pip" install -r "$WORKER_DIR/requirements-worker.txt"
  fi
  mark_done "venv_ready"
  echo "[OK]   Python venv and pinned worker packages installed."
else
  echo "[OK]   Python venv already installed (resuming)."
fi

# 4. Automatic market data sync & integrity verification (no manual copying!)
echo "--- Step 4: Market data sync & integrity check ---"
if [[ "$SKIP_DATA" -eq 1 ]]; then
  echo "[INFO] Skipping local market data sync (--skip-data). Worker can still execute distributed eval jobs via PostgreSQL blobs."
elif ! step_done "data_ready" || [[ ! -s "$WORKER_DIR/futures_top20/data/features_1h.parquet" ]]; then
  if [[ -n "$DATA_FROM_SSH" ]]; then
    echo "[INFO] Syncing market data from coordinator via SSH: $DATA_FROM_SSH"
    if command -v rsync >/dev/null 2>&1; then
      rsync -av --partial "${DATA_FROM_SSH%/}/" "$WORKER_DIR/futures_top20/data/"
    else
      scp -r "${DATA_FROM_SSH%/}/"* "$WORKER_DIR/futures_top20/data/"
    fi
    "$WORKER_DIR/.venv/bin/python" "$WORKER_DIR/futures_top20/download_fapi_1m.py" \
      --out-dir "$WORKER_DIR/futures_top20/data" --verify-only --build-features
  else
    echo "[INFO] Downloading/refreshing top-20 Binance public market data (${DATA_DAYS} days) with SHA-256 verification..."
    "$WORKER_DIR/.venv/bin/python" "$WORKER_DIR/futures_top20/download_fapi_1m.py" \
      --out-dir "$WORKER_DIR/futures_top20/data" \
      --days "$DATA_DAYS" \
      --build-features
  fi
  mark_done "data_ready"
  echo "[OK]   Worker market data synced and integrity-verified."
else
  echo "[OK]   Worker market data already synced and verified (resuming)."
fi

# 5. Systemd service setup
if [[ "$NO_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$HOME/.config/systemd/user/freqai-arena-worker.service" <<UNIT
[Unit]
Description=FreqAI Arena Distributed Worker (${PREFIX}, ${WORKERS} cores, low priority)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${WORKER_DIR}
Environment=OMP_NUM_THREADS=1
Environment=OPENBLAS_NUM_THREADS=1
Environment=MKL_NUM_THREADS=1
Environment=NUMEXPR_NUM_THREADS=1
Environment=PYTHONUNBUFFERED=1
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
ExecStart=${WORKER_DIR}/.venv/bin/python ${WORKER_DIR}/arena_worker_supervisor.py --workers ${WORKERS} --prefix ${PREFIX} --poll-sec 3.0 --env ${WORKER_DIR}/arena_db.env --data-dir ${WORKER_DIR}/futures_top20/data --cache-dir ${WORKER_DIR}/code_cache
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable --now freqai-arena-worker.service
  loginctl enable-linger "$USER" 2>/dev/null || true
  mark_done "systemd_ready"
fi

# 6. Verification
echo "--- Verification ---"
VFAIL=0
if "$WORKER_DIR/.venv/bin/python" -c "import numpy, pandas, pyarrow, psycopg2, sklearn, lightgbm, xgboost, catboost" 2>/dev/null; then
  echo "[OK]   All worker Python packages imported cleanly."
else
  echo "[FAIL] Worker Python package import failed."
  echo "       Fix: Re-run ./workers/join_linux_worker.sh"
  VFAIL=1
fi

if "$WORKER_DIR/.venv/bin/python" - <<PY 2>/dev/null
import pathlib, psycopg2
env = dict(l.split("=", 1) for l in pathlib.Path("$WORKER_DIR/arena_db.env").read_text().splitlines() if "=" in l and not l.strip().startswith("#"))
conn = psycopg2.connect(host=env["ARENA_DB_HOST"], port=int(env["ARENA_DB_PORT"]), dbname=env["ARENA_DB_NAME"], user=env["ARENA_DB_USER"], password=env["ARENA_DB_PASS"], connect_timeout=5)
conn.close()
PY
then
  echo "[OK]   PostgreSQL connection to coordinator (${COORDINATOR_HOST}:${COORDINATOR_PORT}) succeeded."
else
  echo "[FAIL] Could not connect to coordinator PostgreSQL at ${COORDINATOR_HOST}:${COORDINATOR_PORT}."
  echo "       Fix: Check that the server is running, port 5432 is reachable, and ARENA_DB_PASS is correct."
  VFAIL=1
fi

if [[ "$SKIP_DATA" -eq 0 ]]; then
  if "$WORKER_DIR/.venv/bin/python" "$WORKER_DIR/futures_top20/download_fapi_1m.py" --out-dir "$WORKER_DIR/futures_top20/data" --verify-only --build-features >/dev/null 2>&1; then
    echo "[OK]   Local market data integrity verified (all 20 symbols + features_1h.parquet)."
  else
    echo "[FAIL] Local market data integrity check failed."
    echo "       Fix: Re-run ./workers/join_linux_worker.sh"
    VFAIL=1
  fi
fi

if [[ "$NO_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  if systemctl --user is-active --quiet freqai-arena-worker.service; then
    echo "[OK]   Worker service active: freqai-arena-worker.service"
  else
    echo "[FAIL] Worker service is not active."
    echo "       Fix: journalctl --user -u freqai-arena-worker.service -n 40 --no-pager"
    VFAIL=1
  fi
fi

echo ""
echo "Code updates are pulled automatically from PostgreSQL. Lease: 60s, Heartbeat: 10s."
echo "XGBoost jobs remain pinned to Linux. Workers are optional accelerators and never required by the server."
exit "$VFAIL"
