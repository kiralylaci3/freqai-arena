#!/usr/bin/env bash
# FreqAI Arena — One-Click Start & Status Launcher (invoked by Start-FreqAI-Arena.desktop)
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${STATE_DIR:-$HOME/.local/share/freqai-arena}"

if [[ ! -f "$STATE_DIR/.installed" ]]; then
  echo "=== First run detected — starting FreqAI Arena installer ==="
  "$REPO_DIR/install.sh"
else
  echo "=== FreqAI Arena — Starting services & checking status ==="
  if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    for s in freqai-arena-coordinator.service arena-orchestrator.service arena-worker.service freqai-ai-api.service freqtrade-arena.service; do
      if systemctl --user is-enabled --quiet "$s" 2>/dev/null; then
        systemctl --user start "$s" 2>/dev/null || true
      fi
    done
    for t in bnb-fee-keeper.timer freqtrade-ft20-retrain.timer freqtrade-snapshot.timer; do
      if systemctl --user is-enabled --quiet "$t" 2>/dev/null; then
        systemctl --user start "$t" 2>/dev/null || true
      fi
    done
  fi
  echo ""
  echo "Demo WebUI: http://localhost:8080"
  if command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
    [[ -n "$TS_IP" ]] && echo "Tailscale IP: $TS_IP (WebUI: http://$TS_IP:8080)"
  fi
  echo "Live bot: OFF (disabled by design)"
  echo ""
  "$REPO_DIR/scripts/verify.sh" || true
fi

if [[ -t 0 ]]; then
  echo ""
  read -r -p "Press Enter to close this window..." _
fi
