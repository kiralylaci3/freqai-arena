#!/usr/bin/env python3
"""
Exact 3-second polling verification using genuine Binance Futures daily aggTrades zips
import os
from data.binance.vision over the last 7 days (Dec 14-20, 2026) for VAL#1 and VAL#4.
"""
import datetime, io, json, urllib.error, urllib.request, zipfile
import numpy as np
import pandas as pd

BASE_DIR = os.path.expanduser("~/freqtrade/arena/futures_top20")
with open(f"{BASE_DIR}/finalist_trades_14d_futures_top20_v1.json") as f:
    f14 = json.load(f)

END_MS = int(datetime.datetime(2026, 12, 21, 23, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
START_7D = END_MS - 7 * 86400 * 1000
BASE_COST_RT = 0.150

day_cache = {}

def get_3s_day(sym: str, day_str: str) -> pd.DataFrame:
    key = (sym, day_str)
    if key in day_cache:
        return day_cache[key]
    url = f"https://data.binance.vision/data/futures/um/daily/aggTrades/{sym}/{sym}-aggTrades-{day_str}.zip"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
    except urllib.error.HTTPError:
        day_cache[key] = pd.DataFrame(columns=["b", "p"])
        return day_cache[key]
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        name = zf.namelist()[0]
        with zf.open(name) as f:
            first = f.readline().decode("utf-8", errors="ignore")
            has_hdr = not first[0].isdigit()
        with zf.open(name) as f:
            df = pd.read_csv(f, header=0 if has_hdr else None, usecols=[1, 5], names=["p", "t"], dtype={"p": np.float64, "t": np.int64})
    df["b"] = (df["t"] // 3000) * 3000
    agg = df.groupby("b", sort=True)["p"].last().reset_index()
    day_cache[key] = agg
    return agg

def get_3s_ticks(sym: str, start_ms: int, end_ms: int):
    d0 = datetime.datetime.fromtimestamp(start_ms / 1000, datetime.timezone.utc).date()
    d1 = datetime.datetime.fromtimestamp(end_ms / 1000, datetime.timezone.utc).date()
    parts = []
    cur = d0
    while cur <= d1:
        ds = cur.strftime("%Y-%m-%d")
        if ds <= "2026-12-20":
            parts.append(get_3s_day(sym, ds))
        cur += datetime.timedelta(days=1)
    if not parts:
        return []
    df = pd.concat(parts, ignore_index=True)
    df = df[(df["b"] >= start_ms) & (df["b"] <= end_ms)]
    return list(zip(df["b"].tolist(), df["p"].tolist()))

def sim_3s_trade(trade: dict, emode: str, ticks):
    entry_px = trade["entry_px"]
    d = trade["direction"]
    sl_pct = trade["sl_pct"]
    tp_pct = trade["tp_pct"]
    atr_eff = sl_pct / 1.3
    if not ticks:
        return None
    if emode == "be_trail":
        sl, peak = -sl_pct, 0.0
        be_trig, tr_trig, tr_lock, tr_dist = 1.5 * atr_eff, 2.6 * atr_eff, 1.8 * atr_eff, 1.2 * atr_eff
        for tm, px in ticks:
            g = ((px / entry_px - 1.0) if d == 1 else (1.0 - px / entry_px)) * 100.0
            if g <= sl:
                return g - BASE_COST_RT + trade["fund_pct"]
            if g > peak:
                peak = g
                if peak >= be_trig and 0.25 > sl:
                    sl = 0.25
                if peak >= tr_trig:
                    sl = max(sl, tr_lock, peak - tr_dist)
        _, last_px = ticks[-1]
        g = ((last_px / entry_px - 1.0) if d == 1 else (1.0 - last_px / entry_px)) * 100.0
        return g - BASE_COST_RT + trade["fund_pct"]
    elif emode == "stepped_tp":
        sl, tp, stage = -sl_pct, tp_pct, 0
        s1_trig, s1_sl, s1_tp = 2.0 * atr_eff, 1.0 * atr_eff, 4.0 * atr_eff
        s2_trig, s2_sl, s2_tp = 3.5 * atr_eff, 2.4 * atr_eff, 6.0 * atr_eff
        for tm, px in ticks:
            g = ((px / entry_px - 1.0) if d == 1 else (1.0 - px / entry_px)) * 100.0
            if g <= sl:
                return g - BASE_COST_RT + trade["fund_pct"]
            if g >= tp:
                return g - BASE_COST_RT + trade["fund_pct"]
            if stage < 1 and g >= s1_trig:
                sl = max(sl, s1_sl); tp = s1_tp; stage = 1
            if stage < 2 and g >= s2_trig:
                sl = max(sl, s2_sl); tp = s2_tp; stage = 2
        _, last_px = ticks[-1]
        g = ((last_px / entry_px - 1.0) if d == 1 else (1.0 - last_px / entry_px)) * 100.0
        return g - BASE_COST_RT + trade["fund_pct"]
    return None

targets = [
    "s03_ema_trend_pullback__catboost__be_trail",
    "s03_ema_trend_pullback__xgboost__stepped_tp",
]
summary = {}
dec20_end = int(datetime.datetime(2026, 12, 21, 0, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)

for cid in targets:
    blob = f14[cid]
    emode = blob["exit_mode"]
    t7 = [t for t in blob["trades_14d"] if t["entry_time_ms"] >= START_7D and t["exit_time_ms"] <= dec20_end]
    diffs, sum_1m, sum_3s, checked = [], 0.0, 0.0, 0
    for tr in t7:
        ticks = get_3s_ticks(tr["symbol"], tr["entry_time_ms"] + 1, min(tr["exit_time_ms"] + 60000, dec20_end))
        r3s = sim_3s_trade(tr, emode, ticks)
        if r3s is None:
            continue
        r1m = tr["net_ret"]
        diffs.append(round(r3s - r1m, 4))
        sum_1m += r1m
        sum_3s += r3s
        checked += 1
    summary[cid] = {
        "trades_checked_3s": checked,
        "mean_1m_ret_pct": round(sum_1m / checked, 4) if checked else 0.0,
        "mean_3s_ret_pct": round(sum_3s / checked, 4) if checked else 0.0,
        "mean_diff_3s_minus_1m_pct": round(float(np.mean(diffs)), 4) if checked else 0.0,
        "median_diff_pct": round(float(np.median(diffs)), 4) if checked else 0.0,
        "max_abs_diff_pct": round(float(np.max(np.abs(diffs))), 4) if checked else 0.0,
    }
    print(cid, json.dumps(summary[cid]), flush=True)

with open(f"{BASE_DIR}/check_3s_7d.json", "w") as f:
    json.dump(summary, f, indent=2)
