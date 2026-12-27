#!/usr/bin/env bash
set -euo pipefail
unset NO_COLOR
export COLORTERM=truecolor
FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
exec "$FREQTRADE_DIR/.venv/bin/python" "$FREQTRADE_DIR/ftdash_rsi.py" "$@"
