"""Compatibility fix: Binance Credits Trading Mode (BNFCR).
ccxt 4.5.x drops futures balance rows whose updateTime is 0. The BNFCR row of an
account that never moved BNFCR has updateTime 0, but its availableBalance is the
live collateral pool. This wrapper lets ONLY the BNFCR row through, only for
linear USD-M futures balances, only when availableBalance is non-zero.
Undo: delete this file and gb85_bnfcr_balance.pth from the venv site-packages.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _config_paths_from_argv() -> list[Path]:
    paths: list[Path] = []
    argv = list(sys.argv)
    for i, arg in enumerate(argv):
        raw = ""
        if arg == "--config" and i + 1 < len(argv):
            raw = argv[i + 1]
        elif arg.startswith("--config="):
            raw = arg.split("=", 1)[1]
        if raw:
            paths.append(Path(raw).expanduser())
    return paths


def _is_credit_live_bot() -> bool:
    try:
        argv = " ".join(sys.argv)
        if "config_arena_live.json" not in argv:
            return False
        readable = False
        for path in _config_paths_from_argv():
            if path.name != "config_arena_live.json" or not path.is_file():
                continue
            readable = True
            cfg = json.loads(path.read_text(encoding="utf-8"))
            return str(cfg.get("proxy_coin") or "") == "BNFCR" and str(cfg.get("margin_mode") or "") == "cross"
        # Live config name is present even if the file cannot be read yet.
        return (not readable) and "config_arena_live.json" in argv
    except Exception:
        return False


def _patch(cls):
    orig = cls.parse_balance_list
    if getattr(orig, "_gb85_patched", False):
        return

    def parse_balance_list(self, response, type=None, marginMode=None, isPortfolioMargin=False, info=None):
        try:
            if type == "linear" and not isPortfolioMargin and isinstance(response, list):
                new = None
                for i, row in enumerate(response):
                    if not isinstance(row, dict) or row.get("asset") != "BNFCR":
                        continue
                    try:
                        ut = int(row.get("updateTime") or 0)
                        av = float(row.get("availableBalance") or 0)
                    except Exception:
                        continue
                    if ut == 0 and av != 0:
                        if new is None:
                            new = list(response)
                        r2 = dict(row)
                        r2["updateTime"] = 1
                        new[i] = r2
                if new is not None:
                    response = new
        except Exception:
            pass
        return orig(self, response, type, marginMode, isPortfolioMargin, info)

    parse_balance_list._gb85_patched = True
    cls.parse_balance_list = parse_balance_list


if _is_credit_live_bot() or os.environ.get("FREQAI_BNFCR_FIX") == "1":
    try:
        import ccxt.binance as _sync
        _patch(_sync)
    except Exception:
        pass
    try:
        import ccxt.async_support.binance as _async
        _patch(_async)
    except Exception:
        pass
