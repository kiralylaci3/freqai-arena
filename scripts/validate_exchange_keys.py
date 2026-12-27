#!/usr/bin/env python3
"""
Read-only Binance API key validation for FreqAI Arena.
Never places orders. Never prints API keys or secrets.
Public IP is returned to the caller for on-screen display only.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LIVE_FAPI = "https://fapi.binance.com"
DEMO_FAPI = "https://demo-fapi.binance.com"
LIVE_SAPI = "https://api.binance.com"
DEMO_SAPI = "https://demo-api.binance.com"
HTTP_TIMEOUT = 15
ARENA_SYMBOLS = [
    "1000BONKUSDC", "1000PEPEUSDC", "1000SHIBUSDC", "AAVEUSDC",
    "ADAUSDC", "ARBUSDC", "AVAXUSDC", "BCHUSDC",
    "BIOUSDC", "BNBUSDC", "BOMEUSDC", "BTCUSDC",
    "CRVUSDC", "DATAIPUSDC", "DOGEUSDC", "ENAUSDC",
    "ETHUSDC", "ETHFIUSDC", "FILUSDC", "HBARUSDC",
    "HYPEUSDC", "KAITOUSDC", "LINKUSDC", "LTCUSDC",
    "NEARUSDC", "NEOUSDC", "ORDIUSDC", "PENGUUSDC",
    "SOLUSDC", "SUIUSDC", "TIAUSDC", "TRUMPUSDC",
    "TRXUSDC", "UNIUSDC", "WIFUSDC", "WLDUSDC",
    "WLFIUSDC", "XRPUSDC", "ZECUSDC",
]


def _mock_path() -> Path | None:
    raw = os.environ.get("FREQAI_MOCK_EXCHANGE", "").strip()
    return Path(raw) if raw else None


def load_mock() -> dict[str, Any] | None:
    path = _mock_path()
    if path is None:
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def http_get_json(url: str) -> Any:
    req = Request(url, headers={"User-Agent": "freqai-arena-readonly"})
    with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def public_ip() -> str:
    mock = load_mock()
    if mock is not None:
        return str(mock.get("public_ip") or "203.0.113.10")
    try:
        data = http_get_json("https://api.ipify.org?format=json")
        return str(data.get("ip") or "")
    except Exception:
        try:
            req = Request("https://api.ipify.org", headers={"User-Agent": "freqai-arena-readonly"})
            with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.read().decode("utf-8").strip()
        except Exception:
            return ""


def signed_get(base: str, path: str, key: str, secret: str, params: dict | None = None) -> tuple[int, Any]:
    mock = load_mock()
    if mock is not None:
        return mock_signed(mock, base, path, key, secret)

    q = dict(params or {})
    q["recvWindow"] = 10000
    q["timestamp"] = int(time.time() * 1000)
    query = urlencode(q)
    sig = hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    url = f"{base}{path}?{query}&signature={sig}"
    req = Request(url, headers={"X-MBX-APIKEY": key, "User-Agent": "freqai-arena-readonly"})
    try:
        with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        body = ""
        code = getattr(exc, "code", None)
        if hasattr(exc, "read"):
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
        parsed: Any
        try:
            parsed = json.loads(body) if body else {"msg": type(exc).__name__}
        except Exception:
            parsed = {"msg": body or type(exc).__name__}
        return int(code or 0), parsed


def mock_signed(mock: dict, base: str, path: str, key: str, secret: str) -> tuple[int, Any]:
    accounts = mock.get("accounts") or {}
    acc = accounts.get(key)
    if not acc or str(acc.get("secret", "")) != secret or not acc.get("valid", True):
        return 401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}
    if acc.get("ip_restricted") and mock.get("request_ip_allowed") is False:
        return 401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action.", "ip_restricted": True}
    if path.endswith("/account/apiRestrictions") or path.endswith("/apiRestrictions"):
        if acc.get("restrictions_fail"):
            return 500, {"msg": "restrictions unavailable"}
        return 200, {
            "ipRestrict": bool(acc.get("ip_restricted")),
            "enableWithdrawals": bool(acc.get("withdraw")),
            "enableFutures": bool(acc.get("futures", True)),
            "enableReading": True,
        }
    if "/fapi/" in path and path.endswith("/account"):
        if not acc.get("futures", True):
            return 401, {"code": -2015, "msg": "Futures permission missing."}
        usdc = float(acc.get("futures_usdc", 0.0))
        bnfcr = float(acc.get("futures_bnfcr", 0.0))
        assets = acc.get("assets")
        if not assets:
            assets = [{"asset": "USDC", "walletBalance": str(usdc), "availableBalance": str(usdc)}]
            if bnfcr or acc.get("multi_assets_margin"):
                assets.append({"asset": "BNFCR", "walletBalance": str(bnfcr), "availableBalance": str(bnfcr)})
        return 200, {
            "canTrade": True,
            **({} if acc.get("multi_assets_fail") else {"multiAssetsMargin": bool(acc.get("multi_assets_margin"))}),
            "assets": assets,
            "totalWalletBalance": str(acc.get("totalWalletBalance", usdc or bnfcr)),
        }
    if path.endswith("/multiAssetsMargin"):
        if acc.get("multi_assets_fail"):
            return 500, {"msg": "multi-assets mode unavailable"}
        return 200, {"multiAssetsMargin": bool(acc.get("multi_assets_margin"))}
    if path.endswith("/positionSide/dual"):
        return 200, {"dualSidePosition": bool(acc.get("hedge_mode"))}
    if path.endswith("/exchangeInfo"):
        symbols = []
        mins = acc.get("min_notional") or mock.get("min_notional") or {}
        default_min = float(mock.get("default_min_notional", 5.0))
        pairs = mock.get("symbols") or list(ARENA_SYMBOLS)
        for sym in pairs:
            symbols.append({
                "symbol": sym,
                "filters": [{"filterType": "MIN_NOTIONAL", "notional": str(mins.get(sym, default_min))}],
            })
        return 200, {"symbols": symbols}
    return 404, {"msg": f"mock path not implemented: {path}"}


def classify_error(status: int, body: Any, ip: str) -> dict[str, Any]:
    msg = ""
    code = None
    if isinstance(body, dict):
        msg = str(body.get("msg") or "")
        code = body.get("code")
        if body.get("ip_restricted"):
            return {
                "ok": False,
                "reason": "ip_restricted",
                "message": (
                    "This API key is IP-restricted and this machine is not on the whitelist. "
                    f"Add this machine's public IP to the key whitelist: {ip or '(could not detect public IP)'}"
                ),
                "public_ip": ip,
            }
    text = f"{code} {msg}".lower()
    if status in (401, 403) or code in (-2015, -2014, -1022):
        # Binance often returns a combined "Invalid API-key, IP, or permissions" message.
        # Treat it as invalid unless a later restrictions check proves an IP whitelist problem.
        return {
            "ok": False,
            "reason": "invalid_key",
            "message": (
                "The API key or secret is invalid, or this machine is not allowed by the key. "
                f"If the key is IP-restricted, whitelist this machine's public IP: {ip or '(could not detect public IP)'}. "
                "Then re-enter the key and secret."
            ),
            "public_ip": ip,
        }
    return {
        "ok": False,
        "reason": "request_failed",
        "message": f"Read-only key check failed (HTTP {status}). Re-enter the key and secret.",
        "public_ip": ip,
    }


def validate_keys(mode: str, key: str, secret: str) -> dict[str, Any]:
    ip = public_ip()
    if not key or not secret:
        return {"ok": False, "reason": "missing_key", "message": "API key and secret are required.", "public_ip": ip}

    fapi = LIVE_FAPI if mode == "live" else DEMO_FAPI
    sapi = LIVE_SAPI if mode == "live" else DEMO_SAPI

    st, body = signed_get(fapi, "/fapi/v2/account", key, secret)
    if st != 200:
        # Retry v3 if needed
        st3, body3 = signed_get(fapi, "/fapi/v3/account", key, secret)
        if st3 == 200:
            st, body = st3, body3
        else:
            err = classify_error(st, body, ip)
            # Distinguish missing futures permission when restrictions can be read
            rst, rbody = signed_get(sapi, "/sapi/v1/account/apiRestrictions", key, secret)
            if rst == 200 and isinstance(rbody, dict) and not rbody.get("enableFutures", True):
                return {
                    "ok": False,
                    "reason": "missing_futures",
                    "message": "This API key does not have Futures permission. Enable Futures on the key and try again.",
                    "public_ip": ip,
                }
            if rst == 200 and isinstance(rbody, dict) and rbody.get("ipRestrict"):
                return {
                    "ok": False,
                    "reason": "ip_restricted",
                    "message": (
                        "This API key is IP-restricted and this machine is not on the whitelist. "
                        f"Add this machine's public IP to the key whitelist: {ip or '(could not detect public IP)'}"
                    ),
                    "public_ip": ip,
                }
            return err

    restrictions = {}
    rst, rbody = signed_get(sapi, "/sapi/v1/account/apiRestrictions", key, secret)
    if mode == "live" and (rst != 200 or not isinstance(rbody, dict)):
        return {
            "ok": False,
            "reason": "restrictions_unavailable",
            "message": (
                "Could not read this live API key's permissions. The key is refused until "
                "/sapi/v1/account/apiRestrictions succeeds. Check the key, IP whitelist, and permissions, then re-enter it."
            ),
            "public_ip": ip,
        }
    if rst == 200 and isinstance(rbody, dict):
        restrictions = rbody
        if mode == "live" and rbody.get("enableWithdrawals"):
            return {
                "ok": False,
                "reason": "withdrawal_enabled",
                "message": (
                    "This live API key has withdrawal permission. Disable withdrawals on the key, "
                    "keep reading and futures trading enabled, restrict the key to this machine's IP, then re-enter it."
                ),
                "public_ip": ip,
            }
        if not rbody.get("enableFutures", True):
            return {
                "ok": False,
                "reason": "missing_futures",
                "message": "This API key does not have Futures permission. Enable Futures on the key and try again.",
                "public_ip": ip,
            }

    usdc = 0.0
    bnfcr = 0.0
    account_multi = None
    if isinstance(body, dict):
        if "multiAssetsMargin" in body:
            account_multi = bool(body.get("multiAssetsMargin"))
        for asset in body.get("assets") or []:
            name = str(asset.get("asset"))
            bal = float(asset.get("availableBalance") or asset.get("walletBalance") or 0.0)
            if name == "USDC":
                usdc = bal
            elif name == "BNFCR":
                bnfcr = bal

    detected = detect_account_mode(mode, key, secret, account_multi=account_multi)
    if mode == "live" and not detected.get("ok"):
        return {
            "ok": False,
            "reason": detected.get("reason") or "account_mode_unknown",
            "message": detected.get("message") or "Could not detect the Binance futures account mode.",
            "public_ip": ip,
        }
    credit_mode = bool(detected.get("credit_mode")) if mode == "live" else False
    collateral = bnfcr if credit_mode and bnfcr > 0 else usdc
    if credit_mode and collateral <= 0:
        collateral = bnfcr or usdc

    return {
        "ok": True,
        "reason": "ok",
        "message": "API key accepted by a read-only account check.",
        "public_ip": ip,
        "futures_usdc": collateral,
        "futures_usdc_raw": usdc,
        "futures_bnfcr": bnfcr,
        "credit_mode": credit_mode,
        "multi_assets_margin": bool(detected.get("multi_assets_margin")) if mode == "live" else False,
        "account_mode": detected.get("account_mode") if mode == "live" else "demo",
        "account_mode_message": detected.get("message") if mode == "live" else "Demo modes keep isolated margin.",
        "restrictions": {
            "enableWithdrawals": bool(restrictions.get("enableWithdrawals")) if restrictions else None,
            "enableFutures": bool(restrictions.get("enableFutures")) if restrictions else None,
            "ipRestrict": bool(restrictions.get("ipRestrict")) if restrictions else None,
        },
    }


def futures_min_notionals(mode: str) -> dict[str, float]:
    mock = load_mock()
    fapi = LIVE_FAPI if mode == "live" else DEMO_FAPI
    if mock is not None:
        _, body = mock_signed(mock, fapi, "/fapi/v1/exchangeInfo", "x", "x")
        # mock_signed requires a valid key; use public-style fallback
        mins = mock.get("min_notional") or {}
        default_min = float(mock.get("default_min_notional", 5.0))
        symbols = mock.get("symbols") or list(mins) or list(ARENA_SYMBOLS)
        return {s: float(mins.get(s, default_min)) for s in symbols}
    data = http_get_json(f"{fapi}/fapi/v1/exchangeInfo")
    out: dict[str, float] = {}
    for s in data.get("symbols") or []:
        sym = str(s.get("symbol") or "")
        if not sym.endswith("USDC"):
            continue
        min_n = 5.0
        for flt in s.get("filters") or []:
            if flt.get("filterType") in ("MIN_NOTIONAL", "NOTIONAL"):
                raw = flt.get("notional") or flt.get("minNotional")
                if raw is not None:
                    min_n = float(raw)
        out[sym] = min_n
    return out


def to_freqtrade_pair(symbol: str) -> str:
    raw = str(symbol or "").strip()
    if "/" in raw:
        return raw
    if raw.endswith("USDC"):
        return f"{raw[:-4]}/USDC:USDC"
    return raw


def detect_account_mode(
    mode: str,
    key: str,
    secret: str,
    account_multi: bool | None = None,
) -> dict[str, Any]:
    """Read-only Binance futures account-mode detection. Never changes exchange settings."""
    if mode != "live":
        return {
            "ok": True,
            "credit_mode": False,
            "multi_assets_margin": False,
            "account_mode": "demo",
            "message": "Demo modes keep isolated margin.",
        }
    fapi = LIVE_FAPI
    st, body = signed_get(fapi, "/fapi/v1/multiAssetsMargin", key, secret)
    multi = None
    if st == 200 and isinstance(body, dict) and "multiAssetsMargin" in body:
        multi = bool(body.get("multiAssetsMargin"))
    elif account_multi is not None:
        multi = bool(account_multi)
    if multi is None:
        return {
            "ok": False,
            "reason": "account_mode_unknown",
            "credit_mode": False,
            "message": (
                "Could not read whether this live futures account uses Multi-Asset / Credits Trading Mode. "
                "The installer will not guess. Check the key, IP whitelist, and Futures permission, then retry."
            ),
        }
    hedge = False
    pst, pbody = signed_get(fapi, "/fapi/v1/positionSide/dual", key, secret)
    if pst == 200 and isinstance(pbody, dict):
        hedge = bool(pbody.get("dualSidePosition"))
    if hedge:
        return {
            "ok": False,
            "reason": "hedge_mode",
            "credit_mode": multi,
            "multi_assets_margin": multi,
            "message": (
                "This futures account is in Hedge Mode. Freqtrade needs One-way Mode. "
                "Change Position Mode on Binance yourself, then retry. The installer never changes exchange settings."
            ),
        }
    if multi:
        return {
            "ok": True,
            "credit_mode": True,
            "multi_assets_margin": True,
            "account_mode": "credit",
            "message": (
                "Credits Trading Mode detected (multiAssetsMargin true). "
                "The bot will use cross margin, proxy_coin BNFCR, stake currency USDC, and the BNFCR balance fix."
            ),
        }
    return {
        "ok": True,
        "credit_mode": False,
        "multi_assets_margin": False,
        "account_mode": "single_asset",
        "message": "Single-asset futures account detected. The bot will keep isolated margin.",
    }


def plan_live_pairs(futures_usdc: float, mode: str = "live", credit_mode: bool = False) -> dict[str, Any]:
    mins = futures_min_notionals(mode)
    arena = list(ARENA_SYMBOLS)
    tradable_balance = max(0.0, futures_usdc * 0.97)
    # Need at least one slot that can meet the cheapest pair minimum.
    cheapest = min((mins.get(s, 5.0) for s in arena), default=5.0)
    wallet_name = "BNFCR / USDC collateral" if credit_mode else "USDC"
    if futures_usdc <= 0:
        return {
            "ok": False,
            "reason": "usdc_not_in_futures",
            "message": (
                f"No {wallet_name} was found in the USD-M Futures wallet. "
                "Move funds into the Futures wallet yourself. This installer never transfers funds."
            ),
            "pairs": [],
            "max_open_trades": 0,
        }
    if tradable_balance < cheapest:
        return {
            "ok": False,
            "reason": "balance_too_small",
            "message": (
                f"Futures USDC balance {futures_usdc:.2f} is too small for the exchange minimum "
                f"order value ({cheapest:.2f} USDC). Add USDC to the Futures wallet and retry. "
                "Funds are never transferred automatically."
            ),
            "pairs": [],
            "max_open_trades": 0,
        }

    # Choose the largest slot count up to the shared default that still lets at least one pair meet min notional.
    chosen_pairs: list[str] = []
    chosen_symbols: list[str] = []
    chosen_slots = 0
    for slots in range(4, 0, -1):
        stake = tradable_balance / slots
        pairs = [s for s in arena if stake + 1e-9 >= float(mins.get(s, 5.0))]
        if pairs:
            chosen_symbols = pairs
            chosen_pairs = [to_freqtrade_pair(s) for s in pairs]
            chosen_slots = slots
            break
    if not chosen_pairs:
        return {
            "ok": False,
            "reason": "balance_too_small",
            "message": (
                f"Futures USDC balance {futures_usdc:.2f} cannot meet exchange minimum order values. "
                "Add USDC to the Futures wallet and retry. Funds are never transferred automatically."
            ),
            "pairs": [],
            "max_open_trades": 0,
        }
    # Keep the full 39-coin whitelist, including BTC. Slot size is never raised to force a BTC fill.
    chosen_pairs = [to_freqtrade_pair(s) for s in arena]
    excluded = [to_freqtrade_pair(s) for s in arena if s not in chosen_symbols]
    return {
        "ok": True,
        "reason": "ok",
        "message": (
            f"Live Futures wallet has {futures_usdc:.2f} {wallet_name}. "
            f"Using {chosen_slots} max open position(s) and {len(chosen_pairs)} pair(s)."
        ),
        "pairs": chosen_pairs,
        "excluded": excluded,
        "max_open_trades": chosen_slots,
        "futures_usdc": futures_usdc,
        "credit_mode": bool(credit_mode),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only Binance key validation")
    ap.add_argument("--mode", choices=["binance_demo", "live"], required=True)
    ap.add_argument("--key-file", required=True, help="File containing KEY and SECRET lines; never pass secrets on argv")
    ap.add_argument("--plan-live", action="store_true")
    args = ap.parse_args()
    vals = {}
    for line in Path(args.key_file).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    key = vals.get("FREQTRADE__EXCHANGE__KEY") or vals.get("BINANCE_API_KEY") or ""
    secret = vals.get("FREQTRADE__EXCHANGE__SECRET") or vals.get("BINANCE_API_SECRET") or ""
    result = validate_keys(args.mode, key, secret)
    if result.get("ok") and args.plan_live and args.mode == "live":
        plan = plan_live_pairs(
            float(result.get("futures_usdc") or 0.0),
            "live",
            credit_mode=bool(result.get("credit_mode")),
        )
        result["live_plan"] = plan
        if not plan.get("ok"):
            result["ok"] = False
            result["reason"] = plan["reason"]
            result["message"] = plan["message"]
    # Never echo secrets. Public IP is included so the installer can show it on screen.
    print(json.dumps(result))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
