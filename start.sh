#!/usr/bin/env bash
# FreqAI Arena — One-Click Start & Status Launcher
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${STATE_DIR:-$HOME/.local/share/freqai-arena}"
FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
CHANGE_MODE=0
PASSTHRU=()

pause_and_exit() {
  local code="${1:-0}"
  echo ""
  if [[ -t 0 ]]; then
    read -r -p "Press Enter to close this window..." _ || true
  fi
  exit "$code"
}

fail() {
  echo "[FAIL] $1"
  pause_and_exit 1
}

relaunch_in_terminal() {
  if [[ -n "${FREQAI_START_IN_TERMINAL:-}" ]]; then
    return 0
  fi
  if [[ -t 0 && -t 1 ]]; then
    return 0
  fi
  export FREQAI_START_IN_TERMINAL=1
  local cmd
  cmd=$(printf '%q ' "$REPO_DIR/start.sh" "$@")
  if command -v gnome-terminal >/dev/null 2>&1; then
    exec gnome-terminal -- bash -lc "$cmd; exit"
  elif command -v ptyxis >/dev/null 2>&1; then
    exec ptyxis -- bash -lc "$cmd; exit"
  elif command -v kgx >/dev/null 2>&1; then
    exec kgx -- bash -lc "$cmd; exit"
  elif command -v xfce4-terminal >/dev/null 2>&1; then
    exec xfce4-terminal --hold -e "bash -lc $(printf '%q' "$cmd")"
  elif command -v x-terminal-emulator >/dev/null 2>&1; then
    exec x-terminal-emulator -e bash -lc "$cmd"
  else
    msg="No terminal emulator found. Open a terminal in $REPO_DIR and run: ./start.sh"
    echo "[FAIL] $msg"
    if command -v zenity >/dev/null 2>&1; then
      zenity --error --title="FreqAI Arena" --text="$msg" || true
    elif command -v notify-send >/dev/null 2>&1; then
      notify-send "FreqAI Arena" "$msg" || true
    elif command -v xmessage >/dev/null 2>&1; then
      xmessage -center "$msg" || true
    fi
    exit 1
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --change-mode) CHANGE_MODE=1; shift ;;
    *) PASSTHRU+=("$1"); shift ;;
  esac
done

relaunch_in_terminal "${PASSTHRU[@]+"${PASSTHRU[@]}"}" $([[ "$CHANGE_MODE" -eq 1 ]] && echo --change-mode)
cd "$REPO_DIR"

if [[ ! -x "$REPO_DIR/install.sh" ]]; then
  fail "install.sh is missing or not executable in $REPO_DIR"
fi
if [[ ! -x "$REPO_DIR/start.sh" ]]; then
  chmod +x "$REPO_DIR/start.sh" "$REPO_DIR/install.sh" 2>/dev/null || true
fi

mode_label() {
  if [[ -x "$FREQTRADE_DIR/.venv/bin/python" && -f "$REPO_DIR/scripts/trading_mode.py" ]]; then
    STATE_DIR="$STATE_DIR" FREQTRADE_DIR="$FREQTRADE_DIR" "$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/trading_mode.py" label 2>/dev/null || echo "unset"
  elif command -v python3 >/dev/null 2>&1; then
    STATE_DIR="$STATE_DIR" FREQTRADE_DIR="$FREQTRADE_DIR" python3 "$REPO_DIR/scripts/trading_mode.py" label 2>/dev/null || echo "unset"
  else
    echo "unset"
  fi
}

if [[ "$CHANGE_MODE" -eq 1 ]]; then
  echo "=== Change trading mode ==="
  if [[ -x "$FREQTRADE_DIR/.venv/bin/python" ]]; then
    OPEN_JSON="$(STATE_DIR="$STATE_DIR" FREQTRADE_DIR="$FREQTRADE_DIR" "$FREQTRADE_DIR/.venv/bin/python" "$REPO_DIR/scripts/trading_mode.py" open-trades 2>/dev/null || echo '{}')"
    OPEN_N="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1] or "{}"); print(int(d.get("open") or 0))' "$OPEN_JSON" 2>/dev/null || echo 0)"
    if [[ "${OPEN_N:-0}" -gt 0 ]]; then
      fail "Cannot change mode while $OPEN_N position(s) are open in the current mode. Close or wait for those positions to exit first."
    fi
  fi
  "$REPO_DIR/install.sh" --change-mode || fail "Mode change failed. See the messages above."
  pause_and_exit 0
fi

NEED_INSTALL=0
if [[ ! -f "$STATE_DIR/.installed" ]]; then
  NEED_INSTALL=1
fi
if [[ -f "$STATE_DIR/initial_arena.json" ]]; then
  INIT_STATUS="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$STATE_DIR/initial_arena.json" 2>/dev/null || true)"
  if [[ "$INIT_STATUS" != "ok" ]]; then
    NEED_INSTALL=1
  fi
fi
if [[ -f "$STATE_DIR/trading_mode.json" ]]; then
  MODE_NOW="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("mode",""))' "$STATE_DIR/trading_mode.json" 2>/dev/null || true)"
  YES_NOW="$(python3 -c 'import json,sys; print(1 if json.load(open(sys.argv[1])).get("confirm_old_off") else 0)' "$STATE_DIR/trading_mode.json" 2>/dev/null || echo 0)"
  if [[ "$MODE_NOW" != "local_demo" && "$YES_NOW" != "1" ]]; then
    NEED_INSTALL=1
  fi
fi

if [[ "$NEED_INSTALL" -eq 1 ]]; then
  echo "=== First run or unfinished setup — starting FreqAI Arena installer ==="
  if ! "$REPO_DIR/install.sh" "${PASSTHRU[@]+"${PASSTHRU[@]}"}"; then
    fail "Installer failed or the initial Arena test did not produce a winner. Trading was not started. Re-run ./start.sh to resume or retry."
  fi
else
  echo "=== FreqAI Arena — Starting services & checking status ==="
  echo "Active mode: $(mode_label)"
  if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    for s in freqai-arena-coordinator.service arena-orchestrator.service arena-worker.service freqai-ai-api.service freqtrade-arena.service; do
      if systemctl --user is-enabled --quiet "$s" 2>/dev/null; then
        systemctl --user start "$s" 2>/dev/null || true
      fi
    done
    for t in bnb-fee-keeper.timer freqtrade-ft20-retrain.timer freqtrade-snapshot.timer freqtrade-arena-weekly.timer; do
      if systemctl --user is-enabled --quiet "$t" 2>/dev/null; then
        systemctl --user start "$t" 2>/dev/null || true
      fi
    done
  fi
  echo ""
  echo "WebUI: http://localhost:8080"
  if command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
    [[ -n "$TS_IP" ]] && echo "Tailscale IP: $TS_IP (WebUI: http://$TS_IP:8080)"
  fi
  if [[ -f "$FREQTRADE_DIR/arena/active_winner_futures.json" ]]; then
    python3 - <<PY || true
import json, pathlib
w = json.loads(pathlib.Path("$FREQTRADE_DIR/arena/active_winner_futures.json").read_text())
print(f"Active winner: {w.get('strategy_name', w.get('strategy_id'))} / {w.get('model_name', w.get('model_id'))} / {w.get('exit_mode')}")
PY
  else
    echo "Active winner: none yet"
  fi
  echo ""
  "$REPO_DIR/scripts/verify.sh" || true
fi

pause_and_exit 0
