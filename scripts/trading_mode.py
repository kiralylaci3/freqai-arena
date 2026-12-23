#!/usr/bin/env python3
"""Trading-mode state, futures configs, and open-position checks for FreqAI Arena."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

FREQTRADE_DIR = Path(os.environ.get("FREQTRADE_DIR", str(Path.home() / "freqtrade")))
STATE_DIR = Path(os.environ.get("STATE_DIR", str(Path.home() / ".local/share/freqai-arena")))
MODE_PATH = STATE_DIR / "trading_mode.json"
VALID_MODES = ("local_demo", "binance_demo", "live")
LABELS = {
    "local_demo": "Local demo",
    "binance_demo": "Binance demo",
    "live": "LIVE",
}
DB_NAMES = {
    "local_demo": "tradesv3.arena_local_demo.sqlite",
    "binance_demo": "tradesv3.arena_binance_demo.sqlite",
    "live": "tradesv3.arena_live.sqlite",
}
CONFIG_NAMES = {
    "local_demo": "config_arena_local_demo.json",
    "binance_demo": "config_arena_futures.json",
    "live": "config_arena_live.json",
}

ARENA_PAIRS = [
    "1000PEPE/USDC:USDC", "AAVE/USDC:USDC", "ADA/USDC:USDC", "AVAX/USDC:USDC",
    "BCH/USDC:USDC", "BNB/USDC:USDC", "BTC/USDC:USDC", "DOGE/USDC:USDC",
    "ENA/USDC:USDC", "ETH/USDC:USDC", "FIL/USDC:USDC", "LINK/USDC:USDC",
    "LTC/USDC:USDC", "NEAR/USDC:USDC", "SOL/USDC:USDC", "SUI/USDC:USDC",
    "UNI/USDC:USDC", "WLD/USDC:USDC", "XRP/USDC:USDC", "ZEC/USDC:USDC",
]


def load_mode() -> dict:
    if not MODE_PATH.exists():
        return {}
    try:
        return json.loads(MODE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_mode(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MODE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, MODE_PATH)
    os.chmod(MODE_PATH, 0o600)


def mode_label(mode: str | None = None) -> str:
    m = mode or load_mode().get("mode") or ""
    return LABELS.get(m, "unset")


def config_path(mode: str | None = None) -> Path:
    m = mode or load_mode().get("mode") or "binance_demo"
    return FREQTRADE_DIR / "user_data" / CONFIG_NAMES[m]


def db_path(mode: str | None = None) -> Path:
    m = mode or load_mode().get("mode") or "binance_demo"
    return FREQTRADE_DIR / "user_data" / DB_NAMES[m]


def sqlite_open_trades(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            cur = con.execute("SELECT COUNT(*) FROM trades WHERE is_open = 1")
            row = cur.fetchone()
            return int(row[0] if row else 0)
        finally:
            con.close()
    except Exception:
        return 0


def open_trades_for_mode(mode: str | None = None) -> int:
    return sqlite_open_trades(db_path(mode))


def any_open_trades() -> dict[str, int]:
    return {m: sqlite_open_trades(FREQTRADE_DIR / "user_data" / DB_NAMES[m]) for m in VALID_MODES}


def demo_ccxt_urls() -> dict:
    return {
        "api": {
            "public": "https://demo-api.binance.com/api/v3",
            "private": "https://demo-api.binance.com/api/v3",
            "fapiPublic": "https://demo-fapi.binance.com/fapi/v1",
            "fapiPublicV2": "https://demo-fapi.binance.com/fapi/v2",
            "fapiPublicV3": "https://demo-fapi.binance.com/fapi/v3",
            "fapiPrivate": "https://demo-fapi.binance.com/fapi/v1",
            "fapiPrivateV2": "https://demo-fapi.binance.com/fapi/v2",
            "fapiPrivateV3": "https://demo-fapi.binance.com/fapi/v3",
        }
    }


def to_freqtrade_pair(symbol: str) -> str:
    raw = str(symbol or "").strip()
    if "/" in raw:
        return raw
    if raw.endswith("USDC"):
        return f"{raw[:-4]}/USDC:USDC"
    return raw


def base_futures_config(mode: str, dry_run_wallet: float, pairs: list[str], max_open_trades: int) -> dict:
    dry = mode == "local_demo"
    exchange: dict = {
        "name": "binance",
        "key": "",
        "secret": "",
        "pair_whitelist": [to_freqtrade_pair(p) for p in pairs],
        "pair_blacklist": [],
    }
    if mode in ("local_demo", "binance_demo"):
        exchange["ccxt_config"] = {
            "enableRateLimit": True,
            "urls": demo_ccxt_urls(),
            "options": {
                "enableDemoTrading": mode == "binance_demo",
                "defaultType": "future",
                "fetchMarkets": {"types": ["linear"], "loadAllOptions": False},
            },
        }
        exchange["ccxt_async_config"] = dict(exchange["ccxt_config"])
    else:
        exchange["ccxt_config"] = {"enableRateLimit": True, "options": {"defaultType": "future"}}
        exchange["ccxt_async_config"] = {"enableRateLimit": True, "options": {"defaultType": "future"}}
    stop_on_exchange = mode != "local_demo"
    return {
        "trading_mode": "futures",
        "margin_mode": "isolated",
        "max_open_trades": max_open_trades,
        "stake_currency": "USDC",
        "stake_amount": "unlimited",
        "tradable_balance_ratio": 0.97,
        "dry_run": dry,
        "dry_run_wallet": dry_run_wallet,
        "cancel_open_orders_on_exit": False,
        "timeframe": "1h",
        "entry_pricing": {
            "price_side": "same",
            "use_order_book": True,
            "order_book_top": 1,
        },
        "exit_pricing": {
            "price_side": "same",
            "use_order_book": True,
            "order_book_top": 1,
        },
        "order_types": {
            "entry": "limit",
            "exit": "limit",
            "emergency_exit": "market",
            "force_entry": "market",
            "force_exit": "market",
            "stoploss": "market",
            "stoploss_on_exchange": stop_on_exchange,
            "stoploss_on_exchange_interval": 60,
            "stoploss_on_exchange_limit_ratio": 0.99,
        },
        "exchange": exchange,
        "pairlists": [{"method": "StaticPairList"}],
        "api_server": {
            "enabled": True,
            "listen_ip_address": "127.0.0.1",
            "listen_port": 8080,
            "verbosity": "error",
            "enable_openapi": False,
            "jwt_secret_key": "",
            "ws_token": "",
            "CORS_origins": [],
            "username": "freqtrader",
            "password": "",
        },
        "bot_name": f"freqtrade-arena-{mode}",
        "db_url": f"sqlite:///user_data/{DB_NAMES[mode]}",
        "initial_state": "running",
        "force_entry_enable": False,
        "internals": {"process_throttle_secs": 3},
        "ft20_winner_path": str(FREQTRADE_DIR / "arena" / "active_winner_futures.json"),
    }


def ensure_config_trading_blocks(path: Path, mode: str) -> None:
    """Keep protective order settings on configs restored or rewritten later."""
    if not path.exists():
        return
    cfg = json.loads(path.read_text(encoding="utf-8"))
    fresh = base_futures_config(mode, float(cfg.get("dry_run_wallet") or 5000.0), (cfg.get("exchange") or {}).get("pair_whitelist") or ARENA_PAIRS, int(cfg.get("max_open_trades") or 4))
    for key in ("entry_pricing", "exit_pricing", "order_types"):
        cfg[key] = fresh[key]
    exchange = cfg.setdefault("exchange", {})
    exchange["ccxt_async_config"] = fresh["exchange"]["ccxt_async_config"]
    if "ccxt_config" not in exchange:
        exchange["ccxt_config"] = fresh["exchange"]["ccxt_config"]
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def write_mode_config(
    mode: str,
    dry_run_wallet: float = 5000.0,
    pairs: list[str] | None = None,
    max_open_trades: int = 4,
    api_password: str | None = None,
    jwt_secret: str | None = None,
    ws_token: str | None = None,
) -> Path:
    path = config_path(mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    cfg = base_futures_config(mode, dry_run_wallet, pairs or ARENA_PAIRS, max_open_trades)
    api = existing.get("api_server") or {}
    cfg["api_server"]["password"] = api_password or api.get("password") or os.urandom(12).hex()
    cfg["api_server"]["jwt_secret_key"] = jwt_secret or api.get("jwt_secret_key") or os.urandom(32).hex()
    cfg["api_server"]["ws_token"] = ws_token or api.get("ws_token") or os.urandom(24).hex()
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    p_set = sub.add_parser("set")
    p_set.add_argument("--mode", choices=VALID_MODES, required=True)
    p_set.add_argument("--dry-run-wallet", type=float, default=5000.0)
    p_set.add_argument("--confirm-old-off", action="store_true")
    p_set.add_argument("--live-started-once", action="store_true")
    p_write = sub.add_parser("write-config")
    p_write.add_argument("--mode", choices=VALID_MODES, required=True)
    p_write.add_argument("--dry-run-wallet", type=float, default=5000.0)
    p_write.add_argument("--max-open-trades", type=int, default=5)
    p_write.add_argument("--pairs-json", default="")
    sub.add_parser("open-trades")
    sub.add_parser("label")
    args = ap.parse_args()

    if args.cmd == "show":
        print(json.dumps(load_mode()))
        return 0
    if args.cmd == "label":
        print(mode_label())
        return 0
    if args.cmd == "open-trades":
        data = load_mode()
        mode = data.get("mode")
        print(json.dumps({"mode": mode, "open": open_trades_for_mode(mode) if mode else 0, "all": any_open_trades()}))
        return 0
    if args.cmd == "set":
        data = load_mode()
        data["mode"] = args.mode
        data["dry_run_wallet"] = args.dry_run_wallet
        if args.confirm_old_off:
            data["confirm_old_off"] = True
        if args.live_started_once:
            data["live_started_once"] = True
        save_mode(data)
        print(json.dumps(data))
        return 0
    if args.cmd == "write-config":
        pairs = json.loads(args.pairs_json) if args.pairs_json else None
        if pairs:
            pairs = [to_freqtrade_pair(p) for p in pairs]
        path = write_mode_config(args.mode, args.dry_run_wallet, pairs, args.max_open_trades)
        print(str(path))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
