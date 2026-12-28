#!/usr/bin/env python3
"""
10-minute automatic BNB Fee Keeper for Binance Spot (Demo & Live).
Checks free BNB value as a percentage of total Spot equity in USDC.
If free BNB < 5.0%, buys BNBUSDC via MARKET quoteOrderQty up to 6.0% target
(respecting exchange MIN_NOTIONAL/NOTIONAL and strict safety caps).
Never logs or prints API keys or secrets.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Budapest")
LOG_PATH = Path.home() / "freqtrade/arena/bnb_fee_keeper.log"
SECRETS_DIR = Path.home() / ".config/freqai-secrets"

TARGETS = [
    {
        "name": "demo",
        "env_file": SECRETS_DIR / "binance_demo.env",
        "base_url": "https://demo-api.binance.com",
    },
    {
        "name": "live",
        "env_file": SECRETS_DIR / "binance_live.env",
        "base_url": "https://api.binance.com",
    },
]

THRESHOLD_PCT = 0.01
TARGET_PCT = 0.02
MIN_TRIGGER_USDC = 3.0
MAX_TRIGGER_USDC = 15.0
MAX_TARGET_USDC = 30.0
MAX_EQUITY_CAP_PCT = 0.10
FREE_USDC_BUFFER = 0.50
HTTP_TIMEOUT = 15


def now_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def append_log(line: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(f"[{now_str()}] {line}\n")


def load_keys(env_path: Path) -> Tuple[str, str]:
    if not env_path.exists():
        raise FileNotFoundError(f"Missing env file: {env_path}")
    vals: Dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        vals[k] = v

    api_key = vals.get("BINANCE_API_KEY") or vals.get("FREQTRADE__EXCHANGE__KEY") or ""
    api_secret = vals.get("BINANCE_API_SECRET") or vals.get("FREQTRADE__EXCHANGE__SECRET") or ""
    if not api_key or not api_secret:
        raise ValueError(f"API credentials not found in {env_path.name}")
    return api_key, api_secret


def get_time_offset_ms(session: requests.Session, base_url: str) -> int:
    try:
        t0 = int(time.time() * 1000)
        r = session.get(f"{base_url}/api/v3/time", timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        server_time = int(r.json()["serverTime"])
        t1 = int(time.time() * 1000)
        local_mid = (t0 + t1) // 2
        return server_time - local_mid
    except Exception:
        return 0


def signed_request(
    session: requests.Session,
    method: str,
    base_url: str,
    path: str,
    api_key: str,
    api_secret: str,
    time_offset_ms: int,
    params: Dict[str, object] | None = None,
) -> dict:
    q: Dict[str, object] = dict(params or {})
    q["recvWindow"] = 10000
    q["timestamp"] = int(time.time() * 1000) + time_offset_ms
    query_str = urlencode(q)
    signature = hmac.new(
        api_secret.encode("utf-8"),
        query_str.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    full_query = f"{query_str}&signature={signature}"
    url = f"{base_url}{path}?{full_query}"
    headers = {"X-MBX-APIKEY": api_key}
    resp = session.request(method, url, headers=headers, timeout=HTTP_TIMEOUT)
    if not resp.ok:
        # Never include headers or full URL (which has signature) in error
        try:
            err_body = resp.json()
            code = err_body.get("code")
            msg = err_body.get("msg")
            raise RuntimeError(f"HTTP {resp.status_code} Binance error code={code} msg={msg}")
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError(f"HTTP {resp.status_code} on {path}")
    return resp.json()


def get_prices(session: requests.Session, base_url: str) -> Dict[str, float]:
    r = session.get(f"{base_url}/api/v3/ticker/price", timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    prices: Dict[str, float] = {}
    for item in r.json():
        try:
            prices[item["symbol"]] = float(item["price"])
        except (KeyError, ValueError, TypeError):
            continue
    return prices


def get_min_notional(session: requests.Session, base_url: str, symbol: str = "BNBUSDC") -> float:
    default_min = 5.0
    try:
        r = session.get(
            f"{base_url}/api/v3/exchangeInfo",
            params={"symbol": symbol},
            timeout=HTTP_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        for s in data.get("symbols", []):
            if s.get("symbol") == symbol:
                for flt in s.get("filters", []):
                    ftype = flt.get("filterType")
                    if ftype in ("NOTIONAL", "MIN_NOTIONAL") and "minNotional" in flt:
                        val = float(flt["minNotional"])
                        if val > 0:
                            return val
    except Exception:
        pass
    return default_min


def price_in_usdc(asset: str, prices: Dict[str, float], usdt_usdc: float) -> float | None:
    if asset == "USDC":
        return 1.0
    if asset == "USDT":
        return usdt_usdc
    if asset in ("FDUSD", "BUSD", "TUSD", "USDP"):
        direct = prices.get(f"{asset}USDC")
        if direct and direct > 0:
            return direct
        return 1.0

    direct = prices.get(f"{asset}USDC")
    if direct and direct > 0:
        return direct

    via_usdt = prices.get(f"{asset}USDT")
    if via_usdt and via_usdt > 0:
        return via_usdt * usdt_usdc

    via_btc = prices.get(f"{asset}BTC")
    btc_usdc = prices.get("BTCUSDC")
    if via_btc and via_btc > 0 and btc_usdc and btc_usdc > 0:
        return via_btc * btc_usdc

    return None


def ensure_bnb_burn_enabled(
    session: requests.Session,
    base_url: str,
    api_key: str,
    api_secret: str,
    offset_ms: int,
    name: str,
) -> None:
    if name != 'live':
        return
    try:
        st = signed_request(
            session, 'GET', base_url, '/sapi/v1/bnbBurn', api_key, api_secret, offset_ms
        )
        spot_on = bool(st.get('spotBNBBurn'))
        margin_on = bool(st.get('interestBNBBurn'))
        if not spot_on or not margin_on:
            signed_request(
                session,
                'POST',
                base_url,
                '/sapi/v1/bnbBurn',
                api_key,
                api_secret,
                offset_ms,
                params={'spotBNBBurn': 'true', 'interestBNBBurn': 'true'},
            )
            append_log(
                f'target={name} status=BNB_BURN_ENABLED prev_spot={spot_on} prev_margin={margin_on}'
            )
    except Exception as exc:
        append_log(f'target={name} status=BNB_BURN_CHECK_WARN err={type(exc).__name__}: {exc}')


def process_target(name: str, env_file: Path, base_url: str) -> None:
    if name == 'live':
        try:
            import json as _json
            _st_p = Path.home() / 'freqtrade/user_data/live_portfolio_state.json'
            if _st_p.exists():
                _st = _json.loads(_st_p.read_text(encoding='utf-8'))
                _now = time.time()
                if any(r.get('bot') == 'spot' and (_now - float(r.get('ts', 0))) < 40.0 for r in (_st.get('reservations') or [])):
                    append_log("target=live status=SKIP reason='spot entry transfer in progress'")
                    return
        except Exception:
            pass
    api_key, api_secret = load_keys(env_file)
    session = requests.Session()
    try:
        offset_ms = get_time_offset_ms(session, base_url)
        ensure_bnb_burn_enabled(session, base_url, api_key, api_secret, offset_ms, name)
        account = signed_request(
            session, "GET", base_url, "/api/v3/account", api_key, api_secret, offset_ms
        )
        prices = get_prices(session, base_url)

        usdt_usdc = prices.get("USDTUSDC")
        if not usdt_usdc or usdt_usdc <= 0:
            usdc_usdt = prices.get("USDCUSDT")
            usdt_usdc = (1.0 / usdc_usdt) if (usdc_usdt and usdc_usdt > 0) else 1.0

        bnb_price_usdc = prices.get("BNBUSDC")
        if not bnb_price_usdc or bnb_price_usdc <= 0:
            bnb_usdt = prices.get("BNBUSDT")
            bnb_price_usdc = (bnb_usdt * usdt_usdc) if (bnb_usdt and bnb_usdt > 0) else 0.0
        if bnb_price_usdc <= 0:
            raise RuntimeError("Unable to determine BNBUSDC price")

        total_equity_usdc = 0.0
        free_bnb = 0.0
        free_usdc = 0.0

        for bal in account.get("balances", []):
            asset = bal.get("asset", "")
            free_amt = float(bal.get("free", 0.0) or 0.0)
            locked_amt = float(bal.get("locked", 0.0) or 0.0)
            total_amt = free_amt + locked_amt

            if asset == "BNB":
                free_bnb = free_amt
            elif asset == "USDC":
                free_usdc = free_amt

            if total_amt <= 0.0:
                continue

            px = price_in_usdc(asset, prices, usdt_usdc)
            if px is None:
                continue
            val = total_amt * px
            if val < 0.01:
                continue
            total_equity_usdc += val

        if total_equity_usdc <= 0.0:
            append_log(
                f"target={name} status=SKIP reason=zero_equity "
                f"total_equity_usdc=0.00 free_bnb={free_bnb:.6f} free_usdc={free_usdc:.2f}"
            )
            return

        free_bnb_usdc = free_bnb * bnb_price_usdc
        bnb_pct = free_bnb_usdc / total_equity_usdc

        trigger_usdc = min(max(total_equity_usdc * THRESHOLD_PCT, MIN_TRIGGER_USDC), MAX_TRIGGER_USDC)
        target_usdc = min(total_equity_usdc * TARGET_PCT, MAX_TARGET_USDC)

        if free_bnb_usdc >= trigger_usdc:
            append_log(
                f"target={name} status=OK msg='no top-up needed' "
                f"total_equity_usdc={total_equity_usdc:.2f} free_bnb={free_bnb:.6f} "
                f"free_bnb_usdc={free_bnb_usdc:.2f} bnb_pct={bnb_pct*100:.2f}% "
                f"trigger_usdc={trigger_usdc:.2f} target_usdc={target_usdc:.2f} "
                f"free_usdc={free_usdc:.2f} bnb_price_usdc={bnb_price_usdc:.2f}"
            )
            return

        # Below trigger -> top up to 2% (capped at 30 USDC, min order ~5.50 USDC)
        min_notional = get_min_notional(session, base_url, "BNBUSDC")
        needed_usdc = max(0.0, target_usdc - free_bnb_usdc)
        min_order = max(min_notional * 1.10, 5.50)

        if free_usdc < min_order:
            append_log(
                f"target={name} status=SKIP reason='insufficient free USDC' "
                f"total_equity_usdc={total_equity_usdc:.2f} free_bnb={free_bnb:.6f} "
                f"free_bnb_usdc={free_bnb_usdc:.2f} bnb_pct={bnb_pct*100:.2f}% "
                f"free_usdc={free_usdc:.2f} min_order={min_order:.2f}"
            )
            return

        hard_cap = min(free_usdc - FREE_USDC_BUFFER, total_equity_usdc * MAX_EQUITY_CAP_PCT)
        buy_usdc = min(max(needed_usdc, min_order), hard_cap)
        buy_usdc_floored = math.floor(buy_usdc * 100.0) / 100.0

        if buy_usdc_floored < min_notional:
            append_log(
                f"target={name} status=SKIP reason='capped order below min_notional' "
                f"total_equity_usdc={total_equity_usdc:.2f} free_bnb={free_bnb:.6f} "
                f"free_bnb_usdc={free_bnb_usdc:.2f} bnb_pct={bnb_pct*100:.2f}% "
                f"free_usdc={free_usdc:.2f} capped_usdc={buy_usdc_floored:.2f} "
                f"min_notional={min_notional:.2f}"
            )
            return

        quote_order_qty = f"{buy_usdc_floored:.2f}"
        order = signed_request(
            session,
            "POST",
            base_url,
            "/api/v3/order",
            api_key,
            api_secret,
            offset_ms,
            params={
                "symbol": "BNBUSDC",
                "side": "BUY",
                "type": "MARKET",
                "quoteOrderQty": quote_order_qty,
            },
        )
        order_id = order.get("orderId")
        executed_qty = float(order.get("executedQty", 0.0) or 0.0)
        spent_usdc = float(order.get("cummulativeQuoteQty", 0.0) or 0.0)
        new_free_bnb = free_bnb + executed_qty
        new_free_bnb_usdc = new_free_bnb * bnb_price_usdc
        new_bnb_pct = (new_free_bnb_usdc / total_equity_usdc) if total_equity_usdc > 0 else 0.0

        append_log(
            f"target={name} status=BOUGHT order_id={order_id} "
            f"total_equity_usdc={total_equity_usdc:.2f} "
            f"prev_bnb={free_bnb:.6f} prev_bnb_pct={bnb_pct*100:.2f}% "
            f"bought_bnb={executed_qty:.6f} spent_usdc={spent_usdc:.2f} "
            f"est_new_bnb={new_free_bnb:.6f} est_new_bnb_pct={new_bnb_pct*100:.2f}% "
            f"free_usdc_before={free_usdc:.2f} bnb_price_usdc={bnb_price_usdc:.2f}"
        )
    finally:
        session.close()


def is_live_bot_started() -> bool:
    for arg in ('is-active', 'is-enabled'):
        res = subprocess.run(
            ['systemctl', '--user', arg, '--quiet', 'freqtrade-arena-live.service'],
            check=False,
        )
        if res.returncode == 0:
            return True
    return False


def main() -> None:
    for tgt in TARGETS:
        if tgt['name'] == 'live' and not is_live_bot_started():
            append_log("target=live status=SKIP reason='live bot not started yet'")
            continue
        try:
            process_target(tgt['name'], tgt['env_file'], tgt['base_url'])
        except Exception as exc:
            append_log(f"target={tgt['name']} status=ERROR err={type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
