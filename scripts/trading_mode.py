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

# Live USDC-M futures whitelist (39 coins, including BTC). Tournament data stays on the original 20.
ARENA_PAIRS = [
    "1000BONK/USDC:USDC", "1000PEPE/USDC:USDC", "1000SHIB/USDC:USDC", "AAVE/USDC:USDC",
    "ADA/USDC:USDC", "ARB/USDC:USDC", "AVAX/USDC:USDC", "BCH/USDC:USDC",
    "BIO/USDC:USDC", "BNB/USDC:USDC", "BOME/USDC:USDC", "BTC/USDC:USDC",
    "CRV/USDC:USDC", "DATAIP/USDC:USDC", "DOGE/USDC:USDC", "ENA/USDC:USDC",
    "ETH/USDC:USDC", "ETHFI/USDC:USDC", "FIL/USDC:USDC", "HBAR/USDC:USDC",
    "HYPE/USDC:USDC", "KAITO/USDC:USDC", "LINK/USDC:USDC", "LTC/USDC:USDC",
    "NEAR/USDC:USDC", "NEO/USDC:USDC", "ORDI/USDC:USDC", "PENGU/USDC:USDC",
    "SOL/USDC:USDC", "SUI/USDC:USDC", "TIA/USDC:USDC", "TRUMP/USDC:USDC",
    "TRX/USDC:USDC", "UNI/USDC:USDC", "WIF/USDC:USDC", "WLD/USDC:USDC",
    "WLFI/USDC:USDC", "XRP/USDC:USDC", "ZEC/USDC:USDC",
]
PAIR_BLACKLIST = [
    "(U|USDT|FDUSD|TUSD|USDP|DAI|BUSD|EUR|EURI|AEUR|EURC|GBP|AUD|TRY|BRL|JPY|USD1|RLUSD|USDE|XUSD|USDG|BFUSD|PAXG|XAUT|WBTC|BETH|WBETH|STETH|BNSOL|SOXL)/.*",
    ".*(UP|DOWN|BEAR|BULL)/.*",
]
REPO_DIR = Path(__file__).resolve().parent.parent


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


def credit_mode_enabled(mode: str | None = None, state: dict | None = None) -> bool:
    data = state if state is not None else load_mode()
    m = mode or data.get("mode")
    return m == "live" and bool(data.get("credit_mode"))


def base_futures_config(
    mode: str,
    dry_run_wallet: float,
    pairs: list[str],
    max_open_trades: int,
    credit_mode: bool = False,
) -> dict:
    dry = mode == "local_demo"
    use_credit = bool(credit_mode) and mode == "live"
    exchange: dict = {
        "name": "binance",
        "key": "",
        "secret": "",
        "pair_whitelist": [to_freqtrade_pair(p) for p in pairs],
        "pair_blacklist": list(PAIR_BLACKLIST),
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
    cfg = {
        "trading_mode": "futures",
        "margin_mode": "cross" if use_credit else "isolated",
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
        "force_entry_enable": True,
        "internals": {"process_throttle_secs": 3},
        "ft20_winner_path": str(FREQTRADE_DIR / "arena" / "active_winner_futures.json"),
    }
    if use_credit:
        cfg["proxy_coin"] = "BNFCR"
    return cfg


def venv_site_packages() -> Path | None:
    lib = FREQTRADE_DIR / ".venv" / "lib"
    if not lib.exists():
        return None
    matches = sorted(lib.glob("python*/site-packages"))
    return matches[0] if matches else None


def apply_bnfcr_balance_fix(enable: bool) -> dict:
    """Install or remove the BNFCR ccxt wrapper in the freqtrade venv."""
    site = venv_site_packages()
    patch_dirs = [
        REPO_DIR / "patches",
        FREQTRADE_DIR / "patches",
        Path(__file__).resolve().parent / "patches",
    ]
    src_py = next((d / "gb85_bnfcr_balance.py" for d in patch_dirs if (d / "gb85_bnfcr_balance.py").is_file()), None)
    src_pth = next((d / "gb85_bnfcr_balance.pth" for d in patch_dirs if (d / "gb85_bnfcr_balance.pth").is_file()), None)
    if site is None:
        return {"ok": False, "reason": "venv_missing", "enabled": False}
    dst_py = site / "gb85_bnfcr_balance.py"
    dst_pth = site / "gb85_bnfcr_balance.pth"
    if enable:
        if src_py is None or src_pth is None:
            return {"ok": False, "reason": "patch_missing", "enabled": False}
        dst_py.write_text(src_py.read_text(encoding="utf-8"), encoding="utf-8")
        dst_pth.write_text(src_pth.read_text(encoding="utf-8"), encoding="utf-8")
        return {"ok": True, "enabled": True, "site": str(site)}
    for path in (dst_py, dst_pth):
        if path.exists():
            path.unlink()
    return {"ok": True, "enabled": False, "site": str(site)}


def ensure_config_trading_blocks(path: Path, mode: str, credit_mode: bool | None = None) -> None:
    """Keep protective order settings on configs restored or rewritten later."""
    if not path.exists():
        return
    cfg = json.loads(path.read_text(encoding="utf-8"))
    use_credit = credit_mode_enabled(mode) if credit_mode is None else bool(credit_mode) and mode == "live"
    fresh = base_futures_config(
        mode,
        float(cfg.get("dry_run_wallet") or 5000.0),
        ARENA_PAIRS,
        int(cfg.get("max_open_trades") or 4),
        credit_mode=use_credit,
    )
    for key in ("entry_pricing", "exit_pricing", "order_types", "force_entry_enable", "margin_mode"):
        cfg[key] = fresh[key]
    if use_credit:
        cfg["proxy_coin"] = "BNFCR"
        cfg["stake_currency"] = "USDC"
    else:
        cfg.pop("proxy_coin", None)
    exchange = cfg.setdefault("exchange", {})
    exchange["pair_whitelist"] = list(ARENA_PAIRS)
    exchange["pair_blacklist"] = list(PAIR_BLACKLIST)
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
    credit_mode: bool = False,
) -> Path:
    path = config_path(mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    use_credit = bool(credit_mode) and mode == "live"
    cfg = base_futures_config(mode, dry_run_wallet, pairs or ARENA_PAIRS, max_open_trades, credit_mode=use_credit)
    api = existing.get("api_server") or {}
    cfg["api_server"]["password"] = api_password or api.get("password") or os.urandom(12).hex()
    cfg["api_server"]["jwt_secret_key"] = jwt_secret or api.get("jwt_secret_key") or os.urandom(32).hex()
    cfg["api_server"]["ws_token"] = ws_token or api.get("ws_token") or os.urandom(24).hex()
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    apply_bnfcr_balance_fix(use_credit)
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
    p_set.add_argument("--credit-mode", action="store_true")
    p_set.add_argument("--sound-enabled", action="store_true")
    p_write = sub.add_parser("write-config")
    p_write.add_argument("--mode", choices=VALID_MODES, required=True)
    p_write.add_argument("--dry-run-wallet", type=float, default=5000.0)
    p_write.add_argument("--max-open-trades", type=int, default=4)
    p_write.add_argument("--pairs-json", default="")
    p_write.add_argument("--credit-mode", action="store_true")
    p_refresh = sub.add_parser("refresh-config")
    p_refresh.add_argument("--mode", choices=VALID_MODES, required=True)
    p_refresh.add_argument("--credit-mode", action="store_true")
    p_fix = sub.add_parser("bnfcr-fix")
    p_fix.add_argument("--enable", action="store_true")
    p_fix.add_argument("--disable", action="store_true")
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
        if args.mode == "live":
            data["credit_mode"] = bool(args.credit_mode)
        else:
            data["credit_mode"] = False
        if args.sound_enabled:
            data["sound_enabled"] = True
        save_mode(data)
        print(json.dumps(data))
        return 0
    if args.cmd == "write-config":
        pairs = json.loads(args.pairs_json) if args.pairs_json else None
        if pairs:
            pairs = [to_freqtrade_pair(p) for p in pairs]
        path = write_mode_config(
            args.mode,
            args.dry_run_wallet,
            pairs,
            args.max_open_trades,
            credit_mode=bool(args.credit_mode),
        )
        print(str(path))
        return 0
    if args.cmd == "refresh-config":
        path = config_path(args.mode)
        if not path.exists():
            write_mode_config(args.mode, credit_mode=bool(args.credit_mode))
        else:
            ensure_config_trading_blocks(path, args.mode, credit_mode=bool(args.credit_mode))
            apply_bnfcr_balance_fix(bool(args.credit_mode) and args.mode == "live")
        print(str(config_path(args.mode)))
        return 0
    if args.cmd == "bnfcr-fix":
        if args.enable == args.disable:
            print(json.dumps({"ok": False, "reason": "choose --enable or --disable"}))
            return 2
        result = apply_bnfcr_balance_fix(bool(args.enable))
        print(json.dumps(result))
        return 0 if result.get("ok") else 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
