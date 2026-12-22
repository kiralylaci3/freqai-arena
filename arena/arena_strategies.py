#!/usr/bin/env python3
"""
12 Strictly Causal Trading Strategies + Common Relative-Strength / Cross-Sectional Feature Engine
for the LAN Distributed FreqAI Arena.
"""
import glob
import os
import time
import numpy as np
import pandas as pd

FEE_RT_PCT = 0.20
MAX_HOLD_15M = 288  # 72 hours
SL_ATR_MULT = 1.3
TP_ATR_MULT = 2.6
EXIT_MODES = ("fixed", "be_trail", "stepped_tp")
VALIDATED_EXIT_MODE = "stepped_tp"
SL_MIN_PCT = 1.0
SL_MAX_PCT = 3.5

FEATURE_COLS = [
    "direction",
    "atr_1h_pct",
    "sl_pct",
    "tp_pct",
    "rsi_1h",
    "rsi_1h_delta",
    "rsi_15m",
    "ema_spread_1h",
    "px_vs_ema20_1h",
    "ema20_slope_1h",
    "ema_spread_4h",
    "vol_ratio_1h",
    "vol_surge_24h",
    "bb_width_pct",
    "zscore_48",
    "vwap_dist_pct",
    "macd_hist_norm",
    "wick_rej_dir",
    "body_dir_pct",
    "rs_btc_4h",
    "rs_btc_24h",
    "rs_btc_72h",
    "dir_cs_ret4",
    "dir_cs_ret24",
    "dir_cs_ret72",
    "dir_cs_rsi",
    "btc_regime_aligned",
]


def calc_ema(s: pd.Series, span: int) -> pd.Series:
    return s.ewm(span=span, adjust=False, min_periods=span).mean()


def calc_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_g = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_l = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_g / avg_l.replace(0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr_pct(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    pc = close.shift(1)
    tr = pd.concat([(high - low), (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    return (atr / close.replace(0, np.nan)) * 100.0


def calc_supertrend_dir(high: np.ndarray, low: np.ndarray, close: np.ndarray, atr_abs: np.ndarray, mult: float = 3.0) -> np.ndarray:
    n = len(close)
    st_dir = np.zeros(n, dtype=np.int8)
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    hl2 = 0.5 * (high + low)
    for i in range(1, n):
        if not np.isfinite(atr_abs[i]):
            continue
        bu = hl2[i] + mult * atr_abs[i]
        bl = hl2[i] - mult * atr_abs[i]
        if not np.isfinite(upper[i - 1]):
            upper[i] = bu
            lower[i] = bl
            st_dir[i] = 1
            continue
        upper[i] = bu if (bu < upper[i - 1] or close[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = bl if (bl > lower[i - 1] or close[i - 1] < lower[i - 1]) else lower[i - 1]
        if st_dir[i - 1] == 1:
            st_dir[i] = -1 if close[i] < lower[i] else 1
        else:
            st_dir[i] = 1 if close[i] > upper[i] else -1
    return st_dir


def resample_ohlcv(df15: pd.DataFrame, rule: str) -> pd.DataFrame:
    dt = pd.to_datetime(df15["open_time"], unit="ms", utc=True)
    tmp = df15.copy()
    tmp.index = dt
    agg = tmp.resample(rule, label="left", closed="left").agg(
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
    need = 4 if rule == "1h" else 16
    agg = agg[agg["cnt"] == need].drop(columns=["cnt"]).reset_index(drop=True)
    return agg


class PeriodMarketData:
    """Loads and precomputes all causal 15m/1h/4h & cross-sectional indicators once per period."""

    def __init__(self, data_dir: str, label: str):
        t0 = time.time()
        self.data_dir = data_dir
        self.label = label
        self.symbols = {}

        files = sorted(glob.glob(os.path.join(data_dir, "*_15m.csv.gz")))
        if not files:
            raise FileNotFoundError(f"No *_15m.csv.gz files in {data_dir}")

        btc_path = os.path.join(data_dir, "BTCUSDC_15m.csv.gz")
        if not os.path.exists(btc_path):
            raise FileNotFoundError(f"Missing BTCUSDC_15m.csv.gz in {data_dir}")

        btc15 = pd.read_csv(btc_path)
        btc1h = resample_ohlcv(btc15, "1h")
        btc1h["btc_ret_4h"] = (btc1h["close"] / btc1h["close"].shift(4) - 1.0) * 100.0
        btc1h["btc_ret_24h"] = (btc1h["close"] / btc1h["close"].shift(24) - 1.0) * 100.0
        btc1h["btc_ret_72h"] = (btc1h["close"] / btc1h["close"].shift(72) - 1.0) * 100.0
        btc1h_ref = btc1h[["close_time", "btc_ret_4h", "btc_ret_24h", "btc_ret_72h"]].sort_values("close_time")

        btc4 = resample_ohlcv(btc15, "4h")
        b_e20 = calc_ema(btc4["close"], 20)
        b_e50 = calc_ema(btc4["close"], 50)
        btc4["btc_regime"] = np.where(
            (b_e20 > b_e50) & (btc4["close"] > b_e50), 1,
            np.where((b_e20 < b_e50) & (btc4["close"] < b_e50), -1, 0),
        )
        btc4_ref = btc4[["close_time", "btc_regime"]].sort_values("close_time")

        raw_frames = {}
        cs_list = []

        for path in files:
            sym = os.path.basename(path).replace("_15m.csv.gz", "")
            df15 = pd.read_csv(path)
            if len(df15) < 3000:
                continue
            df15["rsi_15m"] = calc_rsi(df15["close"], 14)

            df1h = resample_ohlcv(df15, "1h")
            if len(df1h) < 300:
                continue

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

            # Wick / body ratios
            rng = (h - l).replace(0, np.nan)
            df1h["lwick"] = (np.minimum(o, c) - l) / rng
            df1h["uwick"] = (h - np.maximum(o, c)) / rng
            df1h["body_pct"] = (c - o) / o.replace(0, np.nan) * 100.0

            # Donchian 20 (strictly prior bars)
            df1h["donch_hi20"] = h.shift(1).rolling(20, min_periods=20).max()
            df1h["donch_lo20"] = l.shift(1).rolling(20, min_periods=20).min()

            # Bollinger Bands (20, 2) + rolling width percentile
            bb_mid = c.rolling(20, min_periods=20).mean()
            bb_std = c.rolling(20, min_periods=20).std()
            df1h["bb_upper"] = bb_mid + 2.0 * bb_std
            df1h["bb_lower"] = bb_mid - 2.0 * bb_std
            df1h["bb_width_pct"] = ((df1h["bb_upper"] - df1h["bb_lower"]) / bb_mid.replace(0, np.nan)) * 100.0
            df1h["bb_width_q25"] = df1h["bb_width_pct"].shift(1).rolling(100, min_periods=40).quantile(0.25)

            # 48-bar Z-score
            z_mean = c.rolling(48, min_periods=30).mean()
            z_std = c.rolling(48, min_periods=30).std().replace(0, np.nan)
            df1h["zscore_48"] = (c - z_mean) / z_std

            # Rolling 24h VWAP
            typ = (h + l + c) / 3.0
            vwap_num = (typ * v).rolling(24, min_periods=12).sum()
            vwap_den = v.rolling(24, min_periods=12).sum().replace(0, np.nan)
            df1h["vwap_24h"] = vwap_num / vwap_den
            df1h["vwap_dist_pct"] = (c - df1h["vwap_24h"]) / df1h["vwap_24h"].replace(0, np.nan) * 100.0

            # SuperTrend (1h, mult=3.0)
            df1h["st_dir"] = calc_supertrend_dir(h.values, l.values, c.values, atr_abs.values, 3.0)

            # MACD (12, 26, 9)
            macd_line = calc_ema(c, 12) - calc_ema(c, 26)
            macd_sig = calc_ema(macd_line, 9)
            df1h["macd_hist"] = macd_line - macd_sig
            df1h["macd_hist_norm"] = df1h["macd_hist"] / c.replace(0, np.nan) * 100.0

            # Keltner Channel (EMA20 +- 1.5*ATR)
            df1h["kc_upper"] = df1h["ema20_1h"] + 1.5 * atr_abs
            df1h["kc_lower"] = df1h["ema20_1h"] - 1.5 * atr_abs

            # 4h indicators merged causally onto 1h
            df4h = resample_ohlcv(df15, "4h")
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

            raw_frames[sym] = (df15, m)
            cs_list.append(m[["close_time", "ret_4h", "ret_24h", "ret_72h", "rsi_1h"]].assign(symbol=sym))

        # Cross-sectional percentile ranks at each 1h timestamp (strictly causal at timestamp t)
        cs_all = pd.concat(cs_list, ignore_index=True)
        for col in ["ret_4h", "ret_24h", "ret_72h", "rsi_1h"]:
            cs_all[f"cs_rank_{col}"] = cs_all.groupby("close_time")[col].rank(pct=True)

        for sym, (df15, m) in raw_frames.items():
            sub_cs = cs_all[cs_all["symbol"] == sym][
                ["close_time", "cs_rank_ret_4h", "cs_rank_ret_24h", "cs_rank_ret_72h", "cs_rank_rsi_1h"]
            ]
            m = m.merge(sub_cs, on="close_time", how="left")
            # Map 1h close_time -> 15m index
            ct15 = df15["close_time"].values
            idx_map = {int(t): idx for idx, t in enumerate(ct15)}
            self.symbols[sym] = {
                "m": m,
                "c15": df15["close"].values,
                "h15": df15["high"].values,
                "l15": df15["low"].values,
                "ct15": ct15,
                "idx_map": idx_map,
            }

        print(f"[data] Loaded {label}: {len(self.symbols)} symbols in {time.time() - t0:.1f}s", flush=True)


def _eval_15m_trade(c15, h15, l15, ct15, idx15, direction, sl_pct, tp_pct, exit_mode: str = "fixed"):
    """
    Strictly causal 15m trade evaluator supporting:
      - fixed: SL = -sl_pct, TP = +tp_pct (1.3x / 2.6x ATR)
      - be_trail: BE (+0.25% gross) at +1.5x ATR; trailing max(+1.8x ATR, peak - 1.2x ATR) at +2.6x ATR
      - stepped_tp: init -1.3x/+2.6x; +2.0x -> SL +1.0x / TP +4.0x; +3.5x -> SL +2.4x / TP +6.0x
    Conservative same-bar rule: ALWAYS checks active SL before TP or updating trailing/step levels.
    """
    if exit_mode not in EXIT_MODES:
        raise ValueError(f"Unknown exit_mode: {exit_mode}")

    n15 = len(c15)
    max_step = min(MAX_HOLD_15M, n15 - 1 - idx15)
    if max_step < 4:
        return None

    entry_px = float(c15[idx15])
    atr_eff = sl_pct / SL_ATR_MULT
    sl_h = h15[idx15 + 1 : idx15 + max_step + 1]
    sl_l = l15[idx15 + 1 : idx15 + max_step + 1]
    end_close = float(c15[idx15 + max_step])

    if direction == 1:
        fav_arr = (sl_h / entry_px - 1.0) * 100.0
        adv_arr = (sl_l / entry_px - 1.0) * 100.0
        end_ret = (end_close / entry_px - 1.0) * 100.0
    else:
        fav_arr = (1.0 - sl_l / entry_px) * 100.0
        adv_arr = (1.0 - sl_h / entry_px) * 100.0
        end_ret = (1.0 - end_close / entry_px) * 100.0

    label = 0
    exit_bars = max_step
    gross_ret = end_ret

    if exit_mode == "fixed":
        neg_sl = -sl_pct
        for step in range(max_step):
            if adv_arr[step] <= neg_sl:
                label = 0
                exit_bars = step + 1
                gross_ret = neg_sl
                break
            if fav_arr[step] >= tp_pct:
                label = 1
                exit_bars = step + 1
                gross_ret = tp_pct
                break
    elif exit_mode == "be_trail":
        sl_b = -sl_pct
        peak_fav = 0.0
        be_trig = 1.5 * atr_eff
        tr_trig = 2.6 * atr_eff
        tr_lock = 1.8 * atr_eff
        tr_dist = 1.2 * atr_eff
        for step in range(max_step):
            if adv_arr[step] <= sl_b:
                exit_bars = step + 1
                gross_ret = sl_b
                break
            fh = float(fav_arr[step])
            if fh > peak_fav:
                peak_fav = fh
            if peak_fav >= be_trig and 0.25 > sl_b:
                sl_b = 0.25
            if peak_fav >= tr_trig:
                cand = max(tr_lock, peak_fav - tr_dist)
                if cand > sl_b:
                    sl_b = cand
        label = 1 if (gross_ret - FEE_RT_PCT) > 0 else 0
    elif exit_mode == "stepped_tp":
        sl_c = -sl_pct
        tp_c = tp_pct
        stage = 0
        s1_trig, s1_sl, s1_tp = 2.0 * atr_eff, 1.0 * atr_eff, 4.0 * atr_eff
        s2_trig, s2_sl, s2_tp = 3.5 * atr_eff, 2.4 * atr_eff, 6.0 * atr_eff
        for step in range(max_step):
            if adv_arr[step] <= sl_c:
                exit_bars = step + 1
                gross_ret = sl_c
                break
            fh = float(fav_arr[step])
            if fh >= tp_c:
                exit_bars = step + 1
                gross_ret = tp_c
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
        label = 1 if (gross_ret - FEE_RT_PCT) > 0 else 0

    net_ret = gross_ret - FEE_RT_PCT
    exit_time_ms = int(ct15[idx15 + exit_bars])
    return label, exit_time_ms, float(net_ret)


def _generate_signal_dir(m: pd.DataFrame, strategy_id: str) -> np.ndarray:
    """Returns int8 array of length len(m): +1 long, -1 short, 0 no signal. Strictly causal."""
    n = len(m)
    sig = np.zeros(n, dtype=np.int8)

    c = m["close"].values
    o = m["open"].values
    h = m["high"].values
    l = m["low"].values
    e20 = m["ema20_1h"].values
    e50 = m["ema50_1h"].values
    rsi = m["rsi_1h"].values
    vol_r = m["vol_ratio_1h"].values
    tr4 = m["trend_4h"].values
    btc_r = m["btc_regime"].values
    lwick = m["lwick"].values
    uwick = m["uwick"].values

    if strategy_id == "v1_fixed_tp1":
        # Bounce + Breakout baseline
        d_hi = m["donch_hi20"].values
        d_lo = m["donch_lo20"].values
        long_c = (tr4 >= 0) & (btc_r >= 0) & (
            ((c > e20) & (l <= e20 * 1.008) & (rsi >= 42) & (rsi <= 65))
            | ((c > d_hi) & (vol_r > 1.15) & (rsi < 72))
        )
        short_c = (tr4 <= 0) & (btc_r <= 0) & (
            ((c < e20) & (h >= e20 * 0.992) & (rsi <= 58) & (rsi >= 35))
            | ((c < d_lo) & (vol_r > 1.15) & (rsi > 28))
        )
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "v2_bo_retest_atr":
        # Breakout-Retest: breakout within prior 2..10 bars, now retesting broken level
        d_hi = m["donch_hi20"].values
        d_lo = m["donch_lo20"].values
        bo_up = (c > d_hi) & (vol_r > 1.1)
        bo_dn = (c < d_lo) & (vol_r > 1.1)
        last_up_idx, last_up_lvl = -999, np.nan
        last_dn_idx, last_dn_lvl = -999, np.nan
        for i in range(60, n):
            if bo_up[i - 1]:
                last_up_idx, last_up_lvl = i - 1, d_hi[i - 1]
            if bo_dn[i - 1]:
                last_dn_idx, last_dn_lvl = i - 1, d_lo[i - 1]
            if 2 <= (i - last_up_idx) <= 10 and tr4[i] >= 0 and btc_r[i] >= 0:
                if l[i] <= last_up_lvl * 1.008 and c[i] >= last_up_lvl * 0.996 and c[i] > o[i]:
                    sig[i] = 1
                    last_up_idx = -999
            elif 2 <= (i - last_dn_idx) <= 10 and tr4[i] <= 0 and btc_r[i] <= 0:
                if h[i] >= last_dn_lvl * 0.992 and c[i] <= last_dn_lvl * 1.004 and c[i] < o[i]:
                    sig[i] = -1
                    last_dn_idx = -999

    elif strategy_id == "s03_ema_trend_pullback":
        long_c = (tr4 == 1) & (e20 > e50) & (l <= e20 * 1.003) & (c > e20) & (c > o) & (rsi >= 45) & (rsi <= 65)
        short_c = (tr4 == -1) & (e20 < e50) & (h >= e20 * 0.997) & (c < e20) & (c < o) & (rsi <= 55) & (rsi >= 35)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s04_donchian_breakout":
        d_hi = m["donch_hi20"].values
        d_lo = m["donch_lo20"].values
        prev_c = np.roll(c, 1)
        prev_hi = np.roll(d_hi, 1)
        prev_lo = np.roll(d_lo, 1)
        long_c = (c > d_hi) & (prev_c <= prev_hi) & (vol_r > 1.3) & (tr4 >= 0)
        short_c = (c < d_lo) & (prev_c >= prev_lo) & (vol_r > 1.3) & (tr4 <= 0)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s05_bb_squeeze_breakout":
        bb_w = m["bb_width_pct"].values
        bb_q = m["bb_width_q25"].values
        bb_u = m["bb_upper"].values
        bb_l = m["bb_lower"].values
        prev_squeeze = np.roll(bb_w < bb_q, 1)
        long_c = prev_squeeze & (c > bb_u) & (tr4 >= 0) & (btc_r >= 0) & (vol_r > 1.1)
        short_c = prev_squeeze & (c < bb_l) & (tr4 <= 0) & (btc_r <= 0) & (vol_r > 1.1)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s06_rsi_mean_reversion":
        bb4_u = m["bb4_upper"].values
        bb4_l = m["bb4_lower"].values
        prev_rsi = np.roll(rsi, 1)
        long_c = (prev_rsi < 28) & (rsi > prev_rsi) & (l <= bb4_l * 1.01) & (c > o)
        short_c = (prev_rsi > 72) & (rsi < prev_rsi) & (h >= bb4_u * 0.99) & (c < o)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s07_zscore_mean_reversion":
        z = m["zscore_48"].values
        long_c = (z < -2.2) & (lwick >= 0.35) & (c > o)
        short_c = (z > 2.2) & (uwick >= 0.35) & (c < o)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s08_cs_momentum_leaders":
        cs24 = m["cs_rank_ret_24h"].values
        cs72 = m["cs_rank_ret_72h"].values
        rs24 = m["rs_btc_24h"].values
        long_c = (cs24 >= 0.88) & (cs72 >= 0.75) & (rs24 > 1.5) & (c > e20) & (tr4 >= 0) & (vol_r > 1.1)
        short_c = (cs24 <= 0.12) & (cs72 <= 0.25) & (rs24 < -1.5) & (c < e20) & (tr4 <= 0) & (vol_r > 1.1)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s09_vwap_reclaim":
        vwap = m["vwap_24h"].values
        prev_c = np.roll(c, 1)
        prev_v = np.roll(vwap, 1)
        long_c = (prev_c < prev_v) & (c > vwap) & (vol_r > 1.4) & (tr4 >= 0) & (c > o)
        short_c = (prev_c > prev_v) & (c < vwap) & (vol_r > 1.4) & (tr4 <= 0) & (c < o)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s10_supertrend_atr":
        st = m["st_dir"].values
        prev_st = np.roll(st, 1)
        long_c = (st == 1) & (prev_st == -1) & (tr4 >= 0)
        short_c = (st == -1) & (prev_st == 1) & (tr4 <= 0)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s11_macd_hist_shift":
        mh = m["macd_hist"].values
        prev_mh = np.roll(mh, 1)
        prev2_mh = np.roll(mh, 2)
        long_c = (tr4 == 1) & (mh > 0) & (prev_mh <= 0) & (mh > prev_mh) & (prev_mh >= prev2_mh) & (c > e20)
        short_c = (tr4 == -1) & (mh < 0) & (prev_mh >= 0) & (mh < prev_mh) & (prev_mh <= prev2_mh) & (c < e20)
        sig[long_c] = 1
        sig[short_c] = -1

    elif strategy_id == "s12_keltner_trend_channel":
        kcu = m["kc_upper"].values
        kcl = m["kc_lower"].values
        prev_c = np.roll(c, 1)
        prev_kcu = np.roll(kcu, 1)
        prev_kcl = np.roll(kcl, 1)
        long_c = (tr4 == 1) & (prev_c <= prev_kcu) & (c > kcu) & (vol_r > 1.1) & (rsi < 74)
        short_c = (tr4 == -1) & (prev_c >= prev_kcl) & (c < kcl) & (vol_r > 1.1) & (rsi > 26)
        sig[long_c] = 1
        sig[short_c] = -1
    else:
        raise ValueError(f"Unknown strategy_id: {strategy_id}")

    sig[:75] = 0
    return sig


def extract_strategy_dataset(market_data: PeriodMarketData, strategy_id: str, exit_mode: str = "fixed") -> pd.DataFrame:
    """Extracts causal signal dataset with features and 15m conservative outcomes."""
    rows = []
    use_fixed = strategy_id == "v1_fixed_tp1"

    for sym, blob in market_data.symbols.items():
        m = blob["m"]
        c15, h15, l15, ct15, idx_map = blob["c15"], blob["h15"], blob["l15"], blob["ct15"], blob["idx_map"]
        sig_dir = _generate_signal_dir(m, strategy_id)
        idxs = np.nonzero(sig_dir)[0]
        if len(idxs) == 0:
            continue

        # Enforce minimum 6h cooldown per symbol to avoid duplicate stacked signals
        last_i = -999
        ct_arr = m["close_time"].values
        atr_arr = m["atr_1h_pct"].values
        for i in idxs:
            if i - last_i < 6:
                continue
            ct = int(ct_arr[i])
            idx15 = idx_map.get(ct)
            if idx15 is None:
                continue
            atr_val = float(atr_arr[i]) if np.isfinite(atr_arr[i]) else np.nan
            if not np.isfinite(atr_val) or atr_val <= 0.05:
                continue

            d = int(sig_dir[i])
            if use_fixed:
                sl_pct = 0.70
                tp_pct = 1.40
            else:
                sl_pct = float(np.clip(SL_ATR_MULT * atr_val, SL_MIN_PCT, SL_MAX_PCT))
                tp_pct = float(np.clip(TP_ATR_MULT * atr_val, 2.0 * SL_MIN_PCT, 2.0 * SL_MAX_PCT))

            res = _eval_15m_trade(c15, h15, l15, ct15, idx15, d, sl_pct, tp_pct, exit_mode=exit_mode)
            if res is None:
                continue
            label, exit_time_ms, net_ret = res
            last_i = i

            r = m.iloc[i]
            rows.append({
                "symbol": sym,
                "entry_time_ms": ct,
                "exit_time_ms": exit_time_ms,
                "label": label,
                "net_ret": net_ret,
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

    if not rows:
        return pd.DataFrame(columns=["symbol", "entry_time_ms", "exit_time_ms", "label", "net_ret"] + FEATURE_COLS)
    df = pd.DataFrame(rows).sort_values("entry_time_ms").reset_index(drop=True)
    return df


def simulate_portfolio(df: pd.DataFrame, max_open: int = 3) -> dict:
    """Realistic concurrent-slot portfolio simulation (1/max_open equity per trade, compounding)."""
    if df is None or len(df) == 0:
        return {"trades": 0, "wr": 0.0, "cum_net": 0.0, "pf": 0.0, "max_dd": 0.0}

    sdf = df.sort_values("entry_time_ms")
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    active = []  # list of (exit_time_ms, symbol, slot_pnl_frac)
    taken_rets = []

    for row in sdf.itertuples(index=False):
        t_in = row.entry_time_ms
        # Close finished trades strictly before t_in
        still_open = []
        for ex_t, sym, ret_pct in active:
            if ex_t <= t_in:
                equity *= 1.0 + (ret_pct / 100.0) / max_open
                if equity > peak:
                    peak = equity
                dd = (peak - equity) / peak * 100.0
                if dd > max_dd:
                    max_dd = dd
            else:
                still_open.append((ex_t, sym, ret_pct))
        active = still_open

        if len(active) >= max_open:
            continue
        if any(sym == row.symbol for _, sym, _ in active):
            continue

        active.append((row.exit_time_ms, row.symbol, float(row.net_ret)))
        taken_rets.append(float(row.net_ret))

    # Close remaining trades in exit order
    for ex_t, sym, ret_pct in sorted(active, key=lambda x: x[0]):
        equity *= 1.0 + (ret_pct / 100.0) / max_open
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

    n = len(taken_rets)
    if n == 0:
        return {"trades": 0, "wr": 0.0, "cum_net": 0.0, "pf": 0.0, "max_dd": 0.0}

    arr = np.array(taken_rets, dtype=float)
    wins = arr[arr > 0]
    losses = arr[arr < 0]
    wr = float((arr > 0).mean() * 100.0)
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(abs(losses.sum())) if len(losses) else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (10.0 if gross_win > 0 else 0.0)
    cum_net = float((equity - 1.0) * 100.0)
    return {
        "trades": int(n),
        "wr": round(wr, 2),
        "cum_net": round(cum_net, 2),
        "pf": round(min(pf, 10.0), 4),
        "max_dd": round(max_dd, 2),
    }
