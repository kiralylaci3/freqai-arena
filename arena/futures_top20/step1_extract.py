#!/usr/bin/env python3
"""
Step 1: Build strictly causal 15m/1h/4h + cross-sectional features from genuine 1m USDC-M perp data,
extract all 12 Arena strategy signal datasets, and simulate all 3 exit modes (fixed, be_trail, stepped_tp)
on 1m bars with conservative same-bar SL-first handling, actual funding rates, and explicit fee+slippage costs.
"""
import datetime
import json
import os
import sys
import time
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.expanduser("~/freqtrade/arena"))
from arena_strategies import (
    FEATURE_COLS,
    SL_ATR_MULT,
    TP_ATR_MULT,
    SL_MIN_PCT,
    SL_MAX_PCT,
    calc_atr_pct,
    calc_ema,
    calc_rsi,
    calc_supertrend_dir,
    _generate_signal_dir,
)

DATA_DIR = os.path.expanduser("~/freqtrade/arena/futures_top20/data")
OUT_DIR = os.path.expanduser("~/freqtrade/arena/futures_top20/datasets")
os.makedirs(OUT_DIR, exist_ok=True)

PAIRS = [
    "BTC", "ETH", "SOL", "BNB", "XRP",
    "ZEC", "DOGE", "NEAR", "ENA", "LINK",
    "UNI", "SUI", "1000PEPE", "AAVE", "LTC",
    "BCH", "WLD", "ADA", "AVAX", "FIL",
]
SYMBOLS = [p + "USDC" for p in PAIRS]

STRATEGIES = [
    ("v1_fixed_tp1", "Bounce + Breakout Baseline"),
    ("v2_bo_retest_atr", "Breakout-Retest ATR"),
    ("s03_ema_trend_pullback", "EMA Trend Pullback"),
    ("s04_donchian_breakout", "Donchian Breakout"),
    ("s05_bb_squeeze_breakout", "BB Squeeze Breakout"),
    ("s06_rsi_mean_reversion", "RSI Mean Reversion"),
    ("s07_zscore_mean_reversion", "Z-Score Mean Reversion"),
    ("s08_cs_momentum_leaders", "Cross-Sectional Momentum"),
    ("s09_vwap_reclaim", "VWAP Reclaim"),
    ("s10_supertrend_atr", "ATR SuperTrend Flip"),
    ("s11_macd_hist_shift", "MACD Histogram Shift"),
    ("s12_keltner_trend_channel", "Keltner Trend Channel"),
]

# Costs (% of notional, round-trip)
FEE_DEMO_RT_PCT = 0.090   # 0.045% taker per side (base case)
FEE_LIVE_RT_PCT = 0.080   # 0.040% taker per side (sensitivity)
SLIP_RT_PCT = 0.060       # 0.030% slippage per side (explicit assumption)
BASE_COST_RT_PCT = FEE_DEMO_RT_PCT + SLIP_RT_PCT  # 0.150% RT

MAX_HOLD_1M = 72 * 60  # 4320 minutes = 72 hours


def resample_from_1m(ot: np.ndarray, ct: np.ndarray, o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, v: np.ndarray, qv: np.ndarray, step_min: int) -> pd.DataFrame:
    """Fast strictly causal resampling from 1m arrays to step_min (15, 60, 240) bars."""
    bucket_ms = step_min * 60 * 1000
    buckets = (ot // bucket_ms) * bucket_ms
    df = pd.DataFrame({
        "bucket": buckets,
        "open_time": ot,
        "close_time": ct,
        "open": o.astype(np.float64),
        "high": h.astype(np.float64),
        "low": l.astype(np.float64),
        "close": c.astype(np.float64),
        "volume": v.astype(np.float64),
        "quote_volume": qv.astype(np.float64),
    })
    agg = df.groupby("bucket", sort=True).agg(
        open_time=("open_time", "first"),
        close_time=("close_time", "last"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        quote_volume=("quote_volume", "sum"),
        cnt=("close", "count"),
    )
    agg = agg[agg["cnt"] == step_min].drop(columns=["cnt"]).reset_index(drop=True)
    return agg


def eval_1m_all_modes(
    c1: np.ndarray, h1: np.ndarray, l1: np.ndarray, ct1: np.ndarray,
    ft: np.ndarray, fr: np.ndarray,
    idx1: int, direction: int, sl_pct: float, tp_pct: float
):
    """
    Strictly causal 1m bar-by-bar simulation for Modes A (fixed), B (be_trail), C (stepped_tp).
    Conservative same-bar rule: ALWAYS check current SL against adverse excursion FIRST
    before checking TP or updating peak_fav / stepped / trailing levels.
    Includes exact realized funding over (entry_time_ms, exit_time_ms].
    """
    n1 = len(c1)
    max_step = min(MAX_HOLD_1M, n1 - 1 - idx1)
    if max_step < 60:
        return None

    entry_px = float(c1[idx1])
    entry_ct = int(ct1[idx1])
    atr_eff = sl_pct / SL_ATR_MULT  # consistent with clamped [1.0%, 3.5%] SL

    sl_h = h1[idx1 + 1 : idx1 + max_step + 1]
    sl_l = l1[idx1 + 1 : idx1 + max_step + 1]
    end_close = float(c1[idx1 + max_step])

    if direction == 1:
        fav_arr = (sl_h / entry_px - 1.0) * 100.0
        adv_arr = (sl_l / entry_px - 1.0) * 100.0
        end_ret = (end_close / entry_px - 1.0) * 100.0
    else:
        fav_arr = (1.0 - sl_l / entry_px) * 100.0
        adv_arr = (1.0 - sl_h / entry_px) * 100.0
        end_ret = (1.0 - end_close / entry_px) * 100.0

    # --- Mode A: fixed ---
    neg_sl = -sl_pct
    sl_hits = np.flatnonzero(adv_arr <= neg_sl)
    tp_hits = np.flatnonzero(fav_arr >= tp_pct)
    first_sl = int(sl_hits[0]) if len(sl_hits) else max_step
    first_tp = int(tp_hits[0]) if len(tp_hits) else max_step
    if first_sl <= first_tp and first_sl < max_step:
        exit_a = first_sl + 1
        gross_a = neg_sl
    elif first_tp < first_sl and first_tp < max_step:
        exit_a = first_tp + 1
        gross_a = tp_pct
    else:
        exit_a = max_step
        gross_a = end_ret

    # --- Mode B: be_trail ---
    sl_b = -sl_pct
    peak_fav = 0.0
    be_trig = 1.5 * atr_eff
    tr_trig = 2.6 * atr_eff
    tr_lock = 1.8 * atr_eff
    tr_dist = 1.2 * atr_eff
    exit_b = max_step
    gross_b = end_ret
    # Fast loop over numpy views (only up to ~4320 bars max, usually exits much earlier)
    adv_list = adv_arr.tolist()
    fav_list = fav_arr.tolist()
    for step in range(max_step):
        if adv_list[step] <= sl_b:
            exit_b = step + 1
            gross_b = sl_b
            break
        fh = fav_list[step]
        if fh > peak_fav:
            peak_fav = fh
            if peak_fav >= be_trig and 0.25 > sl_b:
                sl_b = 0.25
            if peak_fav >= tr_trig:
                cand = peak_fav - tr_dist
                if tr_lock > cand:
                    cand = tr_lock
                if cand > sl_b:
                    sl_b = cand

    # --- Mode C: stepped_tp (matches GrokArenaAIV1.py & arena_strategies.py: s2_sl = 2.4x ATR) ---
    sl_c = -sl_pct
    tp_c = tp_pct
    stage = 0
    s1_trig, s1_sl, s1_tp = 2.0 * atr_eff, 1.0 * atr_eff, 4.0 * atr_eff
    s2_trig, s2_sl, s2_tp = 3.5 * atr_eff, 2.4 * atr_eff, 6.0 * atr_eff
    exit_c = max_step
    gross_c = end_ret
    for step in range(max_step):
        if adv_list[step] <= sl_c:
            exit_c = step + 1
            gross_c = sl_c
            break
        fh = fav_list[step]
        if fh >= tp_c:
            exit_c = step + 1
            gross_c = tp_c
            break
        if stage < 1 and fh >= s1_trig:
            if s1_sl > sl_c:
                sl_c = s1_sl
            tp_c = s1_tp
            stage = 1
        if stage < 2 and fh >= s2_trig:
            if s2_sl > sl_c:
                sl_c = s2_sl
            tp_c = s2_tp
            stage = 2

    def funding_pnl(exit_ms: int) -> float:
        i0 = int(np.searchsorted(ft, entry_ct, side="right"))
        i1 = int(np.searchsorted(ft, exit_ms, side="right"))
        if i1 <= i0:
            return 0.0
        # fundingRate > 0: longs pay (-), shorts receive (+)
        return float((-direction) * fr[i0:i1].sum() * 100.0)

    ex_ms_a = int(ct1[idx1 + exit_a])
    ex_ms_b = int(ct1[idx1 + exit_b])
    ex_ms_c = int(ct1[idx1 + exit_c])

    fund_a = funding_pnl(ex_ms_a)
    fund_b = funding_pnl(ex_ms_b)
    fund_c = funding_pnl(ex_ms_c)

    net_a = float(gross_a - BASE_COST_RT_PCT + fund_a)
    net_b = float(gross_b - BASE_COST_RT_PCT + fund_b)
    net_c = float(gross_c - BASE_COST_RT_PCT + fund_c)

    return (
        ex_ms_a, float(gross_a), fund_a, net_a,
        ex_ms_b, float(gross_b), fund_b, net_b,
        ex_ms_c, float(gross_c), fund_c, net_c,
    )


def compute_buy_and_hold(sym_1h: dict, sym_fund: dict, windows: dict) -> dict:
    """Compute exact 1x perpetual Buy-and-Hold (price return + actual funding - 1x RT demo taker+slip) for BTC and Equal-Weight Top-20."""
    out = {}
    for wname, (t0, t1) in windows.items():
        btc_df = sym_1h["BTCUSDC"]
        btc_sub = btc_df[(btc_df["close_time"] >= t0) & (btc_df["close_time"] <= t1)]
        if len(btc_sub) >= 2:
            p0, p1 = float(btc_sub["close"].iloc[0]), float(btc_sub["close"].iloc[-1])
            ft, fr = sym_fund["BTCUSDC"]
            i0 = int(np.searchsorted(ft, int(btc_sub["close_time"].iloc[0]), side="right"))
            i1 = int(np.searchsorted(ft, int(btc_sub["close_time"].iloc[-1]), side="right"))
            f_pct = float(-fr[i0:i1].sum() * 100.0) if i1 > i0 else 0.0
            btc_net = (p1 / p0 - 1.0) * 100.0 + f_pct - BASE_COST_RT_PCT
        else:
            btc_net = 0.0

        ew_rets = []
        for sym, df in sym_1h.items():
            sub = df[(df["close_time"] >= t0) & (df["close_time"] <= t1)]
            if len(sub) < 24:
                continue
            p0, p1 = float(sub["close"].iloc[0]), float(sub["close"].iloc[-1])
            ft, fr = sym_fund[sym]
            i0 = int(np.searchsorted(ft, int(sub["close_time"].iloc[0]), side="right"))
            i1 = int(np.searchsorted(ft, int(sub["close_time"].iloc[-1]), side="right"))
            f_pct = float(-fr[i0:i1].sum() * 100.0) if i1 > i0 else 0.0
            ew_rets.append((p1 / p0 - 1.0) * 100.0 + f_pct - BASE_COST_RT_PCT)

        out[wname] = {
            "btc_bh_net_pct": round(btc_net, 2),
            "ew_top20_bh_net_pct": round(float(np.mean(ew_rets)) if ew_rets else 0.0, 2),
            "n_pairs_in_ew": len(ew_rets),
            "cash_net_pct": 0.0,
        }
    return out


def main():
    t0 = time.time()
    print("[step1] Loading 1m data and resampling 15m/1h/4h for 20 USDC perps...", flush=True)

    # First load BTC for reference
    btc_k = np.load(os.path.join(DATA_DIR, "BTCUSDC_1m.npz"))
    btc1h = resample_from_1m(
        btc_k["open_time"], btc_k["close_time"], btc_k["open"], btc_k["high"],
        btc_k["low"], btc_k["close"], btc_k["volume"], btc_k["quote_volume"], 60
    )
    btc1h["btc_ret_4h"] = (btc1h["close"] / btc1h["close"].shift(4) - 1.0) * 100.0
    btc1h["btc_ret_24h"] = (btc1h["close"] / btc1h["close"].shift(24) - 1.0) * 100.0
    btc1h["btc_ret_72h"] = (btc1h["close"] / btc1h["close"].shift(72) - 1.0) * 100.0
    btc1h_ref = btc1h[["close_time", "btc_ret_4h", "btc_ret_24h", "btc_ret_72h"]].sort_values("close_time")

    btc4 = resample_from_1m(
        btc_k["open_time"], btc_k["close_time"], btc_k["open"], btc_k["high"],
        btc_k["low"], btc_k["close"], btc_k["volume"], btc_k["quote_volume"], 240
    )
    b_e20 = calc_ema(btc4["close"], 20)
    b_e50 = calc_ema(btc4["close"], 50)
    btc4["btc_regime"] = np.where(
        (b_e20 > b_e50) & (btc4["close"] > b_e50), 1,
        np.where((b_e20 < b_e50) & (btc4["close"] < b_e50), -1, 0),
    )
    btc4_ref = btc4[["close_time", "btc_regime"]].sort_values("close_time")

    raw_frames = {}
    cs_list = []
    sym_1h = {}
    sym_fund = {}

    for sym in SYMBOLS:
        k = np.load(os.path.join(DATA_DIR, f"{sym}_1m.npz"))
        f = np.load(os.path.join(DATA_DIR, f"{sym}_funding.npz"))
        sym_fund[sym] = (f["funding_time"], f["funding_rate"])

        df15 = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 15)
        df15["rsi_15m"] = calc_rsi(df15["close"], 14)

        df1h = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 60)
        sym_1h[sym] = df1h[["close_time", "close"]].copy()

        c = df1h["close"]
        h = df1h["high"]
        l = df1h["low"]
        o = df1h["open"]
        v = df1h["volume"]

        df1h["ema20_1h"] = calc_ema(c, 20)
        df1h["ema50_1h"] = calc_ema(c, 50)
        df1h["ema_spread_1h"] = (df1h["ema20_1h"] - df1h["ema50_1h"]) / df1h["ema50_1h"] * 100.0
        df1h["px_vs_ema20_1h"] = (c - df1h["ema20_1h"]) / df1h["ema20_1h"] * 100.0
        df1h["ema20_slope_1h"] = (df1h["ema20_1h"] - df1h["ema20_1h"].shift(4)) / df1h["ema20_1h"].shift(4) * 100.0
        df1h["rsi_1h"] = calc_rsi(c, 14)
        df1h["rsi_1h_delta"] = df1h["rsi_1h"] - df1h["rsi_1h"].shift(1)
        df1h["atr_1h_pct"] = calc_atr_pct(h, l, c, 14)
        atr_abs = (df1h["atr_1h_pct"] / 100.0) * c

        df1h["vol_ratio_1h"] = v / v.rolling(20, min_periods=10).mean().replace(0, np.nan)
        qv24 = df1h["quote_volume"].rolling(24, min_periods=12).sum()
        qv7d = df1h["quote_volume"].rolling(168, min_periods=48).mean() * 24.0
        df1h["vol_surge_24h"] = qv24 / qv7d.replace(0, np.nan)

        df1h["ret_4h"] = (c / c.shift(4) - 1.0) * 100.0
        df1h["ret_24h"] = (c / c.shift(24) - 1.0) * 100.0
        df1h["ret_72h"] = (c / c.shift(72) - 1.0) * 100.0

        rng = (h - l).replace(0, np.nan)
        df1h["lwick"] = (np.minimum(o, c) - l) / rng
        df1h["uwick"] = (h - np.maximum(o, c)) / rng
        df1h["body_pct"] = (c - o) / o.replace(0, np.nan) * 100.0

        df1h["donch_hi20"] = h.shift(1).rolling(20, min_periods=20).max()
        df1h["donch_lo20"] = l.shift(1).rolling(20, min_periods=20).min()

        bb_mid = c.rolling(20, min_periods=20).mean()
        bb_std = c.rolling(20, min_periods=20).std()
        df1h["bb_upper"] = bb_mid + 2.0 * bb_std
        df1h["bb_lower"] = bb_mid - 2.0 * bb_std
        df1h["bb_width_pct"] = ((df1h["bb_upper"] - df1h["bb_lower"]) / bb_mid.replace(0, np.nan)) * 100.0
        df1h["bb_width_q25"] = df1h["bb_width_pct"].shift(1).rolling(100, min_periods=40).quantile(0.25)

        z_mean = c.rolling(48, min_periods=30).mean()
        z_std = c.rolling(48, min_periods=30).std().replace(0, np.nan)
        df1h["zscore_48"] = (c - z_mean) / z_std

        typ = (h + l + c) / 3.0
        vwap_num = (typ * v).rolling(24, min_periods=12).sum()
        vwap_den = v.rolling(24, min_periods=12).sum().replace(0, np.nan)
        df1h["vwap_24h"] = vwap_num / vwap_den
        df1h["vwap_dist_pct"] = (c - df1h["vwap_24h"]) / df1h["vwap_24h"].replace(0, np.nan) * 100.0

        df1h["st_dir"] = calc_supertrend_dir(h.values, l.values, c.values, atr_abs.values, 3.0)

        macd_line = calc_ema(c, 12) - calc_ema(c, 26)
        macd_sig = calc_ema(macd_line, 9)
        df1h["macd_hist"] = macd_line - macd_sig
        df1h["macd_hist_norm"] = df1h["macd_hist"] / c.replace(0, np.nan) * 100.0

        df1h["kc_upper"] = df1h["ema20_1h"] + 1.5 * atr_abs
        df1h["kc_lower"] = df1h["ema20_1h"] - 1.5 * atr_abs

        df4h = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 240)
        df4h["ema20_4h"] = calc_ema(df4h["close"], 20)
        df4h["ema50_4h"] = calc_ema(df4h["close"], 50)
        df4h["ema_spread_4h"] = (df4h["ema20_4h"] - df4h["ema50_4h"]) / df4h["ema50_4h"] * 100.0
        df4h["trend_4h"] = np.where(
            (df4h["ema20_4h"] > df4h["ema50_4h"]) & (df4h["close"] > df4h["ema50_4h"]), 1,
            np.where((df4h["ema20_4h"] < df4h["ema50_4h"]) & (df4h["close"] < df4h["ema50_4h"]), -1, 0),
        )
        bb4_m = df4h["close"].rolling(20, min_periods=20).mean()
        bb4_s = df4h["close"].rolling(20, min_periods=20).std()
        df4h["bb4_upper"] = bb4_m + 1.8 * bb4_s
        df4h["bb4_lower"] = bb4_m - 1.8 * bb4_s
        df4h_ref = df4h[["close_time", "ema_spread_4h", "trend_4h", "bb4_upper", "bb4_lower"]].sort_values("close_time")

        m = pd.merge_asof(df1h.sort_values("close_time"), df4h_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, btc1h_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, btc4_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, df15[["close_time", "rsi_15m"]].sort_values("close_time"), on="close_time", direction="backward")

        m["rs_btc_4h"] = m["ret_4h"] - m["btc_ret_4h"]
        m["rs_btc_24h"] = m["ret_24h"] - m["btc_ret_24h"]
        m["rs_btc_72h"] = m["ret_72h"] - m["btc_ret_72h"]

        raw_frames[sym] = m
        cs_list.append(m[["close_time", "ret_4h", "ret_24h", "ret_72h", "rsi_1h"]].assign(symbol=sym))

    cs_all = pd.concat(cs_list, ignore_index=True)
    for col in ["ret_4h", "ret_24h", "ret_72h", "rsi_1h"]:
        cs_all[f"cs_rank_{col}"] = cs_all.groupby("close_time")[col].rank(pct=True)

    for sym in SYMBOLS:
        sub_cs = cs_all[cs_all["symbol"] == sym][
            ["close_time", "cs_rank_ret_4h", "cs_rank_ret_24h", "cs_rank_ret_72h", "cs_rank_rsi_1h"]
        ]
        raw_frames[sym] = raw_frames[sym].merge(sub_cs, on="close_time", how="left")

    print(f"[step1] Features built in {time.time() - t0:.1f}s. Computing baselines...", flush=True)

    # Compute Buy & Hold baselines across all key windows
    def ts_ms(y, mo, d, h=0):
        return int(datetime.datetime(y, mo, d, h, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)

    end_ms = ts_ms(2026, 12, 21, 23)
    windows = {
        "full_oos": (ts_ms(2025, 11, 1), end_ms),
        "val": (ts_ms(2025, 11, 1), ts_ms(2026, 8, 1)),
        "holdout": (ts_ms(2026, 8, 1), end_ms),
        "fresh_30d": (end_ms - 30 * 86400 * 1000, end_ms),
        "fresh_14d": (end_ms - 14 * 86400 * 1000, end_ms),
        "fresh_7d": (end_ms - 7 * 86400 * 1000, end_ms),
    }
    baselines = compute_buy_and_hold(sym_1h, sym_fund, windows)
    with open(os.path.join(OUT_DIR, "baselines.json"), "w") as fp:
        json.dump(baselines, fp, indent=2)
    print("[step1] Baselines:", json.dumps(baselines), flush=True)

    # Now extract signals for all 12 strategies and simulate on 1m data symbol by symbol (memory-efficient!)
    strat_rows = {sid: [] for sid, _ in STRATEGIES}
    t_sim = time.time()

    for sym in SYMBOLS:
        k = np.load(os.path.join(DATA_DIR, f"{sym}_1m.npz"))
        ct1 = k["close_time"]
        c1 = k["close"]
        h1 = k["high"]
        l1 = k["low"]
        ft, fr = sym_fund[sym]
        idx_map = {int(t): idx for idx, t in enumerate(ct1)}

        m = raw_frames[sym]
        ct_arr = m["close_time"].values
        atr_arr = m["atr_1h_pct"].values

        for sid, _ in STRATEGIES:
            sig_dir = _generate_signal_dir(m, sid)
            idxs = np.nonzero(sig_dir)[0]
            if len(idxs) == 0:
                continue
            use_fixed = (sid == "v1_fixed_tp1")
            last_i = -999
            for i in idxs:
                if i - last_i < 6:
                    continue
                ct = int(ct_arr[i])
                idx1 = idx_map.get(ct)
                if idx1 is None:
                    continue
                atr_val = float(atr_arr[i])
                if not np.isfinite(atr_val) or atr_val <= 0.1:
                    continue
                if use_fixed:
                    sl_pct = 1.0
                    tp_pct = 1.6
                else:
                    sl_pct = float(np.clip(SL_ATR_MULT * atr_val, SL_MIN_PCT, SL_MAX_PCT))
                    tp_pct = float(np.clip(TP_ATR_MULT * atr_val, 2.0 * SL_MIN_PCT, 2.0 * SL_MAX_PCT))

                d = int(sig_dir[i])
                res = eval_1m_all_modes(c1, h1, l1, ct1, ft, fr, idx1, d, sl_pct, tp_pct)
                if res is None:
                    continue
                last_i = i
                (
                    ex_a, gr_a, fu_a, net_a,
                    ex_b, gr_b, fu_b, net_b,
                    ex_c, gr_c, fu_c, net_c,
                ) = res

                r = m.iloc[i]
                strat_rows[sid].append({
                    "symbol": sym,
                    "entry_time_ms": ct,
                    "entry_px": float(c1[idx1]),
                    "exit_time_fixed": ex_a,
                    "gross_fixed": gr_a,
                    "fund_fixed": fu_a,
                    "net_fixed": net_a,
                    "exit_time_be_trail": ex_b,
                    "gross_be_trail": gr_b,
                    "fund_be_trail": fu_b,
                    "net_be_trail": net_b,
                    "exit_time_stepped_tp": ex_c,
                    "gross_stepped_tp": gr_c,
                    "fund_stepped_tp": fu_c,
                    "net_stepped_tp": net_c,
                    "direction": float(d),
                    "atr_1h_pct": atr_val,
                    "sl_pct": sl_pct,
                    "tp_pct": tp_pct,
                    "rsi_1h": float(r["rsi_1h"]),
                    "rsi_1h_delta": float(r["rsi_1h_delta"]),
                    "rsi_15m": float(r["rsi_15m"]),
                    "ema_spread_1h": float(r["ema_spread_1h"]),
                    "px_vs_ema20_1h": float(r["px_vs_ema20_1h"]),
                    "ema20_slope_1h": float(r["ema20_slope_1h"]),
                    "ema_spread_4h": float(r["ema_spread_4h"]),
                    "vol_ratio_1h": float(r["vol_ratio_1h"]),
                    "vol_surge_24h": float(r["vol_surge_24h"]),
                    "bb_width_pct": float(r["bb_width_pct"]),
                    "zscore_48": float(r["zscore_48"]),
                    "vwap_dist_pct": float(r["vwap_dist_pct"]),
                    "macd_hist_norm": float(r["macd_hist_norm"]),
                    "wick_rej_dir": float(r["lwick"] if d == 1 else r["uwick"]),
                    "body_dir_pct": float(r["body_pct"] * d),
                    "rs_btc_4h": float(r["rs_btc_4h"] * d),
                    "rs_btc_24h": float(r["rs_btc_24h"] * d),
                    "rs_btc_72h": float(r["rs_btc_72h"] * d),
                    "dir_cs_ret4": float(r["cs_rank_ret_4h"] if d == 1 else 1.0 - r["cs_rank_ret_4h"]),
                    "dir_cs_ret24": float(r["cs_rank_ret_24h"] if d == 1 else 1.0 - r["cs_rank_ret_24h"]),
                    "dir_cs_ret72": float(r["cs_rank_ret_72h"] if d == 1 else 1.0 - r["cs_rank_ret_72h"]),
                    "dir_cs_rsi": float(r["cs_rank_rsi_1h"] if d == 1 else 1.0 - r["cs_rank_rsi_1h"]),
                    "btc_regime_aligned": float(r["btc_regime"] * d),
                })

    summary = {}
    for sid, sname in STRATEGIES:
        df = pd.DataFrame(strat_rows[sid]).sort_values("entry_time_ms").reset_index(drop=True)
        out_path = os.path.join(OUT_DIR, f"{sid}.parquet")
        df.to_parquet(out_path, index=False)
        n_long = int((df["direction"] == 1).sum())
        n_short = int((df["direction"] == -1).sum())
        summary[sid] = {"rows": len(df), "long": n_long, "short": n_short}
        print(f"[step1] {sid:26s} | rows={len(df):5d} (L={n_long:4d}, S={n_short:4d})", flush=True)

    print(f"[step1] ALL 12 strategies extracted & 1m-simulated in {time.time() - t_sim:.1f}s (total {time.time() - t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
