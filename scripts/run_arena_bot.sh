#!/usr/bin/env bash
# Start the single FreqAI Arena bot in the remembered trading mode.
# Never starts more than one mode. Never prints API keys.
set -euo pipefail

FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
STATE_DIR="${STATE_DIR:-$HOME/.local/share/freqai-arena}"
SECRETS_DIR="${SECRETS_DIR:-$HOME/.config/freqai-secrets}"
MODE_PY="$FREQTRADE_DIR/trading_mode.py"
if [[ ! -f "$MODE_PY" ]]; then
  MODE_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/trading_mode.py"
fi

MODE="$("$FREQTRADE_DIR/.venv/bin/python" "$MODE_PY" show | "$FREQTRADE_DIR/.venv/bin/python" -c 'import json,sys; print(json.load(sys.stdin).get("mode",""))')"
if [[ -z "$MODE" ]]; then
  echo "[FAIL] Trading mode is not set. Run ./start.sh first." >&2
  exit 1
fi

CONFIG=""
ENV_FILE=""
case "$MODE" in
  local_demo)
    CONFIG="$FREQTRADE_DIR/user_data/config_arena_local_demo.json"
    ;;
  binance_demo)
    CONFIG="$FREQTRADE_DIR/user_data/config_arena_futures.json"
    ENV_FILE="$SECRETS_DIR/binance_demo.env"
    ;;
  live)
    CONFIG="$FREQTRADE_DIR/user_data/config_arena_live.json"
    ENV_FILE="$SECRETS_DIR/binance_live.env"
    ;;
  *)
    echo "[FAIL] Unknown trading mode: $MODE" >&2
    exit 1
    ;;
esac

if [[ ! -f "$CONFIG" ]]; then
  echo "[FAIL] Missing config for mode $MODE: $CONFIG" >&2
  exit 1
fi

if [[ -n "$ENV_FILE" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "[FAIL] Missing secrets file for mode $MODE." >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

echo "[INFO] Starting FreqAI Arena bot in mode: $MODE"
exec "$FREQTRADE_DIR/.venv/bin/freqtrade" trade --config "$CONFIG" --strategy GrokArenaFuturesGenericV1
