#!/usr/bin/env bash
set -euo pipefail
unset NO_COLOR
export COLORTERM=truecolor
exec "$HOME/freqtrade/.venv/bin/python" "$HOME/freqtrade/ftdash_arena.py" "$@"
