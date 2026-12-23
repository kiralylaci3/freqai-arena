#!/usr/bin/env python3
"""
ft20_core.py — Self-contained deterministic core for the Distributed Top-20 USDC Perpetuals Arena.
Runs identically on Linux and Windows.
"""
import datetime
import hashlib
import io
import json
import math
import os
import pathlib
import warnings
import numpy as np
import pandas as pd
import psycopg2
import psycopg2.extras

from sklearn.ensemble import ExtraTreesClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")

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
STRAT_NAME = dict(STRATEGIES)

ML_MODELS = [
    ("lightgbm", "LightGBM"),
    ("xgboost", "XGBoost"),
    ("catboost", "CatBoost"),
    ("extratrees", "ExtraTrees"),
    ("logistic_ridge", "L2 Logistic Regression"),
    ("mlp_nn", "MLP Neural Net"),
]
ALL_MODELS = ML_MODELS + [("none_rules_only", "Rules Only (No ML)")]
MODEL_NAME = dict(ALL_MODELS)

EXIT_MODES = ("fixed", "be_trail", "stepped_tp")
EXIT_SPECS = {
    "fixed": "Mode A Fixed: SL -1.3x ATR (clamped 1.0%..3.5%), TP +2.6x ATR; 72h max hold",
    "be_trail": "Mode B BE+Trail: init -1.3x ATR; +1.5x -> BE +0.25%; +2.6x -> trail max(+1.8x, peak - 1.2x); 72h max hold",
    "stepped_tp": "Mode C Stepped Dynamic Target Raise: init -1.3x/+2.6x ATR; +2.0x -> SL +1.0x / TP +4.0x; +3.5x -> SL +2.4x / TP +6.0x; 72h max hold",
}

FEATURE_COLS = [
    "direction", "atr_1h_pct", "sl_pct", "tp_pct", "rsi_1h", "rsi_1h_delta", "rsi_15m",
    "ema_spread_1h", "px_vs_ema20_1h", "ema20_slope_1h", "ema_spread_4h",
    "vol_ratio_1h", "vol_surge_24h", "bb_width_pct", "zscore_48", "vwap_dist_pct",
    "macd_hist_norm", "wick_rej_dir", "body_dir_pct",
    "rs_btc_4h", "rs_btc_24h", "rs_btc_72h",
    "dir_cs_ret4", "dir_cs_ret24", "dir_cs_ret72", "dir_cs_rsi", "btc_regime_aligned",
]

SL_ATR_MULT = 1.3
TP_ATR_MULT = 2.6
SL_MIN_PCT = 1.0
SL_MAX_PCT = 3.5
MAX_HOLD_1M = 72 * 60  # 4320 minutes = 72 hours

# Costs (% of notional, round-trip)
FEE_DEMO_RT_PCT = 0.090   # 0.045% taker per side (base case)
FEE_LIVE_RT_PCT = 0.080   # 0.040% taker per side (live real-size case)
SLIP_RT_PCT = 0.060       # 0.030% slippage per side (explicit assumption)
BASE_COST_RT_PCT = FEE_DEMO_RT_PCT + SLIP_RT_PCT  # 0.150% RT
LIVE_COST_RT_PCT = FEE_LIVE_RT_PCT + SLIP_RT_PCT  # 0.140% RT

MAX_OPEN = 4
EQUITY_UTIL = 0.97
POS_FRAC = EQUITY_UTIL / MAX_OPEN  # 0.2425
THR_GRID = [0.45, 0.50, 0.55, 0.60]

def ts_ms(y: int, mo: int, d: int, h: int = 0) -> int:
    return int(datetime.datetime(y, mo, d, h, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)

END_MS = ts_ms(2026, 12, 21, 23)
VAL_START_MS = ts_ms(2025, 11, 1)
# Holdout strictly Oct-Dec 2026 (untouched until selection on VAL is final!)
HOLDOUT_START_MS = ts_ms(2026, 10, 1)
FRESH_30D_MS = END_MS - 30 * 86400 * 1000
FRESH_14D_MS = END_MS - 14 * 86400 * 1000
FRESH_7D_MS = END_MS - 7 * 86400 * 1000

# 11 VAL monthly folds (Nov 2025 .. Sep 2026) + 3 HOLDOUT monthly folds (Oct .. Dec 2026)
FOLD_BOUNDS = [
    ("2025-11", ts_ms(2025, 11, 1), ts_ms(2025, 12, 1)),
    ("2025-12", ts_ms(2025, 12, 1), ts_ms(2026, 1, 1)),
    ("2026-01", ts_ms(2026, 1, 1), ts_ms(2026, 2, 1)),
    ("2026-02", ts_ms(2026, 2, 1), ts_ms(2026, 3, 1)),
    ("2026-03", ts_ms(2026, 3, 1), ts_ms(2026, 4, 1)),
    ("2026-04", ts_ms(2026, 4, 1), ts_ms(2026, 5, 1)),
    ("2026-05", ts_ms(2026, 5, 1), ts_ms(2026, 6, 1)),
    ("2026-06", ts_ms(2026, 6, 1), ts_ms(2026, 7, 1)),
    ("2026-07", ts_ms(2026, 7, 1), ts_ms(2026, 8, 1)),
    ("2026-08", ts_ms(2026, 8, 1), ts_ms(2026, 9, 1)),
    ("2026-09", ts_ms(2026, 9, 1), ts_ms(2026, 10, 1)),
    # Holdout (Oct-Dec 2026):
    ("2026-10", ts_ms(2026, 10, 1), ts_ms(2026, 11, 1)),
    ("2026-11", ts_ms(2026, 11, 1), ts_ms(2026, 12, 1)),
    ("2026-12", ts_ms(2026, 12, 1), END_MS),
]
FOLD_MAP = {fid: (t0, t1) for fid, t0, t1 in FOLD_BOUNDS}


def get_fold_bounds(fold_id: str) -> tuple[int, int]:
    """Return (start_ms, end_ms) for any YYYY-MM monthly fold dynamically."""
    parts = fold_id.split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        y, mo = int(parts[0]), int(parts[1])
        ny, nmo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        return ts_ms(y, mo, 1), ts_ms(ny, nmo, 1)
    return FOLD_MAP[fold_id]


def build_monthly_folds(end_ms: int, start_ym: tuple[int, int] = (2025, 11)) -> list[str]:
    """Build list of YYYY-MM fold IDs from start_ym up to the month containing end_ms - 1."""
    if end_ms <= ts_ms(start_ym[0], start_ym[1], 1):
        return []
    end_dt = datetime.datetime.fromtimestamp((end_ms - 1) / 1000.0, datetime.timezone.utc)
    y, mo = start_ym
    folds = []
    while (y, mo) <= (end_dt.year, end_dt.month):
        folds.append(f"{y:04d}-{mo:02d}")
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return folds

PERIOD_BUCKETS = [
    ("2025_NovDec_VAL", ts_ms(2025, 11, 1), ts_ms(2026, 1, 1)),
    ("2026_Q1_VAL", ts_ms(2026, 1, 1), ts_ms(2026, 4, 1)),
    ("2026_Q2_VAL", ts_ms(2026, 4, 1), ts_ms(2026, 7, 1)),
    ("2026_Q3_VAL", ts_ms(2026, 7, 1), ts_ms(2026, 10, 1)),
    ("2026_Oct_HO", ts_ms(2026, 10, 1), ts_ms(2026, 11, 1)),
    ("2026_Nov_HO", ts_ms(2026, 11, 1), ts_ms(2026, 12, 1)),
    ("2026_Dec_HO", ts_ms(2026, 12, 1), END_MS),
]


def load_db_env(env_path: str | None = None) -> dict:
    candidates = []
    if env_path:
        candidates.append(pathlib.Path(env_path))
    here = pathlib.Path(__file__).resolve().parent
    candidates.append(here / "arena_db.env")
    candidates.append(pathlib.Path.home() / ".config" / "freqai-secrets" / "arena_db.env")
    for p in candidates:
        if p.exists():
            env = {}
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
            return env
    raise FileNotFoundError(f"arena_db.env not found in {candidates}")


def connect_db(env: dict):
    hosts = [env.get("ARENA_DB_HOST", "127.0.0.1")]
    fb = env.get("ARENA_DB_HOST_FALLBACK", "")
    if fb and fb not in hosts:
        hosts.append(fb)
    if "127.0.0.1" not in hosts and os.name != "nt":
        hosts.insert(0, "127.0.0.1")
    last_err = None
    for h in hosts:
        try:
            conn = psycopg2.connect(
                host=h,
                port=int(env.get("ARENA_DB_PORT", "5432")),
                dbname=env.get("ARENA_DB_NAME", "freqai_arena"),
                user=env.get("ARENA_DB_USER", "arena_worker"),
                password=env["ARENA_DB_PASS"],
                connect_timeout=5,
            )
            return conn, h
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Could not connect to PostgreSQL: {last_err}")


def canonical_hash(obj) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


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


def generate_signal_dir(m: pd.DataFrame, strategy_id: str) -> np.ndarray:
    n = len(m)
    sig = np.zeros(n, dtype=np.int8)
    o = m["open"].values
    c = m["close"].values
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


def eval_1m_all_modes(c1, h1, l1, ct1, ft, fr, idx1: int, direction: int, sl_pct: float, tp_pct: float):
    """Conservative 1m bar-by-bar simulation (always check SL before TP/step/trail) + exact funding."""
    n1 = len(c1)
    max_step = min(MAX_HOLD_1M, n1 - 1 - idx1)
    if max_step < 60:
        return None

    entry_px = float(c1[idx1])
    entry_ct = int(ct1[idx1])
    atr_eff = sl_pct / SL_ATR_MULT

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

    # Mode A: fixed
    neg_sl = -sl_pct
    sl_hits = np.flatnonzero(adv_arr <= neg_sl)
    tp_hits = np.flatnonzero(fav_arr >= tp_pct)
    first_sl = int(sl_hits[0]) if len(sl_hits) else max_step
    first_tp = int(tp_hits[0]) if len(tp_hits) else max_step
    if first_sl <= first_tp and first_sl < max_step:
        exit_a, gross_a = first_sl + 1, neg_sl
    elif first_tp < first_sl and first_tp < max_step:
        exit_a, gross_a = first_tp + 1, tp_pct
    else:
        exit_a, gross_a = max_step, end_ret

    adv_list = adv_arr.tolist()
    fav_list = fav_arr.tolist()

    # Mode B: be_trail
    sl_b = -sl_pct
    peak_fav = 0.0
    be_trig, tr_trig, tr_lock, tr_dist = 1.5 * atr_eff, 2.6 * atr_eff, 1.8 * atr_eff, 1.2 * atr_eff
    exit_b, gross_b = max_step, end_ret
    for step in range(max_step):
        if adv_list[step] <= sl_b:
            exit_b, gross_b = step + 1, sl_b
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

    # Mode C: stepped_tp (matches GrokArenaAIV1.py: s2_sl = 2.4x ATR)
    sl_c, tp_c, stage = -sl_pct, tp_pct, 0
    s1_trig, s1_sl, s1_tp = 2.0 * atr_eff, 1.0 * atr_eff, 4.0 * atr_eff
    s2_trig, s2_sl, s2_tp = 3.5 * atr_eff, 2.4 * atr_eff, 6.0 * atr_eff
    exit_c, gross_c = max_step, end_ret
    for step in range(max_step):
        if adv_list[step] <= sl_c:
            exit_c, gross_c = step + 1, sl_c
            break
        fh = fav_list[step]
        if fh >= tp_c:
            exit_c, gross_c = step + 1, tp_c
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
        return float((-direction) * fr[i0:i1].sum() * 100.0)

    ex_ms_a, ex_ms_b, ex_ms_c = int(ct1[idx1 + exit_a]), int(ct1[idx1 + exit_b]), int(ct1[idx1 + exit_c])
    fund_a, fund_b, fund_c = funding_pnl(ex_ms_a), funding_pnl(ex_ms_b), funding_pnl(ex_ms_c)
    return (
        ex_ms_a, float(gross_a), fund_a, float(gross_a - BASE_COST_RT_PCT + fund_a),
        ex_ms_b, float(gross_b), fund_b, float(gross_b - BASE_COST_RT_PCT + fund_b),
        ex_ms_c, float(gross_c), fund_c, float(gross_c - BASE_COST_RT_PCT + fund_c),
    )


def extract_pair_strategy(sym: str, strategy_id: str, m: pd.DataFrame, data_dir: str) -> pd.DataFrame:
    """Deterministic extraction for one (symbol, strategy_id) job."""
    k = np.load(os.path.join(data_dir, f"{sym}_1m.npz"))
    f = np.load(os.path.join(data_dir, f"{sym}_funding.npz"))
    ct1, c1, h1, l1 = k["close_time"], k["close"], k["high"], k["low"]
    ft, fr = f["funding_time"], f["funding_rate"]
    idx_map = {int(t): idx for idx, t in enumerate(ct1)}

    sig_dir = generate_signal_dir(m, strategy_id)
    idxs = np.nonzero(sig_dir)[0]
    use_fixed = (strategy_id == "v1_fixed_tp1")
    ct_arr = m["close_time"].values
    atr_arr = m["atr_1h_pct"].values

    rows = []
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
            sl_pct, tp_pct = 1.0, 1.6
        else:
            sl_pct = float(np.clip(SL_ATR_MULT * atr_val, SL_MIN_PCT, SL_MAX_PCT))
            tp_pct = float(np.clip(TP_ATR_MULT * atr_val, 2.0 * SL_MIN_PCT, 2.0 * SL_MAX_PCT))

        d = int(sig_dir[i])
        res = eval_1m_all_modes(c1, h1, l1, ct1, ft, fr, idx1, d, sl_pct, tp_pct)
        if res is None:
            continue
        last_i = i
        (ex_a, gr_a, fu_a, net_a, ex_b, gr_b, fu_b, net_b, ex_c, gr_c, fu_c, net_c) = res
        r = m.iloc[i]
        rows.append({
            "symbol": sym,
            "entry_time_ms": ct,
            "entry_px": float(c1[idx1]),
            "exit_time_fixed": ex_a, "gross_fixed": gr_a, "fund_fixed": fu_a, "net_fixed": net_a,
            "exit_time_be_trail": ex_b, "gross_be_trail": gr_b, "fund_be_trail": fu_b, "net_be_trail": net_b,
            "exit_time_stepped_tp": ex_c, "gross_stepped_tp": gr_c, "fund_stepped_tp": fu_c, "net_stepped_tp": net_c,
            "direction": float(d), "atr_1h_pct": atr_val, "sl_pct": sl_pct, "tp_pct": tp_pct,
            "rsi_1h": float(r["rsi_1h"]), "rsi_1h_delta": float(r["rsi_1h_delta"]), "rsi_15m": float(r["rsi_15m"]),
            "ema_spread_1h": float(r["ema_spread_1h"]), "px_vs_ema20_1h": float(r["px_vs_ema20_1h"]),
            "ema20_slope_1h": float(r["ema20_slope_1h"]), "ema_spread_4h": float(r["ema_spread_4h"]),
            "vol_ratio_1h": float(r["vol_ratio_1h"]), "vol_surge_24h": float(r["vol_surge_24h"]),
            "bb_width_pct": float(r["bb_width_pct"]), "zscore_48": float(r["zscore_48"]),
            "vwap_dist_pct": float(r["vwap_dist_pct"]), "macd_hist_norm": float(r["macd_hist_norm"]),
            "wick_rej_dir": float(r["lwick"] if d == 1 else r["uwick"]),
            "body_dir_pct": float(r["body_pct"] * d),
            "rs_btc_4h": float(r["rs_btc_4h"] * d), "rs_btc_24h": float(r["rs_btc_24h"] * d), "rs_btc_72h": float(r["rs_btc_72h"] * d),
            "dir_cs_ret4": float(r["cs_rank_ret_4h"] if d == 1 else 1.0 - r["cs_rank_ret_4h"]),
            "dir_cs_ret24": float(r["cs_rank_ret_24h"] if d == 1 else 1.0 - r["cs_rank_ret_24h"]),
            "dir_cs_ret72": float(r["cs_rank_ret_72h"] if d == 1 else 1.0 - r["cs_rank_ret_72h"]),
            "dir_cs_rsi": float(r["cs_rank_rsi_1h"] if d == 1 else 1.0 - r["cs_rank_rsi_1h"]),
            "btc_regime_aligned": float(r["btc_regime"] * d),
        })

    cols = [
        "symbol", "entry_time_ms", "entry_px",
        "exit_time_fixed", "gross_fixed", "fund_fixed", "net_fixed",
        "exit_time_be_trail", "gross_be_trail", "fund_be_trail", "net_be_trail",
        "exit_time_stepped_tp", "gross_stepped_tp", "fund_stepped_tp", "net_stepped_tp",
    ] + FEATURE_COLS
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows)[cols].sort_values("entry_time_ms").reset_index(drop=True)


def make_model(model_id: str, n_jobs: int = 1):
    if model_id == "none_rules_only":
        return None
    if model_id == "lightgbm":
        from lightgbm import LGBMClassifier
        return LGBMClassifier(
            n_estimators=250, learning_rate=0.03, num_leaves=15, max_depth=4,
            min_child_samples=40, subsample=0.8, colsample_bytree=0.8,
            reg_alpha=1.0, reg_lambda=5.0, random_state=42, deterministic=True,
            n_jobs=n_jobs, verbose=-1,
        )
    if model_id == "xgboost":
        from xgboost import XGBClassifier
        return XGBClassifier(
            n_estimators=250, learning_rate=0.03, max_depth=4, min_child_weight=25,
            subsample=0.8, colsample_bytree=0.8, reg_alpha=1.0, reg_lambda=5.0,
            eval_metric="logloss", random_state=42, n_jobs=n_jobs, verbosity=0,
        )
    if model_id == "catboost":
        from catboost import CatBoostClassifier
        return CatBoostClassifier(
            iterations=300, learning_rate=0.03, depth=4, l2_leaf_reg=8.0,
            random_seed=42, thread_count=n_jobs, verbose=0,
        )
    if model_id == "extratrees":
        return Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("clf", ExtraTreesClassifier(
                n_estimators=250, max_depth=7, min_samples_leaf=25,
                max_features="sqrt", random_state=42, n_jobs=n_jobs,
            )),
        ])
    if model_id == "logistic_ridge":
        return Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=42)),
        ])
    if model_id == "mlp_nn":
        return Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", MLPClassifier(
                hidden_layer_sizes=(32, 16), alpha=0.5, max_iter=200,
                early_stopping=True, validation_fraction=0.15, random_state=42,
            )),
        ])
    raise ValueError(f"Unknown model_id: {model_id}")


def eval_single_fold(df: pd.DataFrame, model_id: str, exit_mode: str, fold_id: str) -> dict:
    """Strictly purged walk-forward fold evaluation: train ONLY on exit_time < fold_start."""
    f_start, f_end = get_fold_bounds(fold_id)
    tin = df["entry_time_ms"].values
    tex = df[f"exit_time_{exit_mode}"].values
    te_idx = np.flatnonzero((tin >= f_start) & (tin < f_end))
    if len(te_idx) == 0:
        return {"indices": [], "probs": []}

    tr_mask = tex < f_start
    n_tr = int(tr_mask.sum())
    if n_tr < 50:
        probs = [0.5] * len(te_idx)
        return {"indices": te_idx.tolist(), "probs": probs}

    y_all = (df[f"net_{exit_mode}"].values > 0.0).astype(np.int32)
    y_tr = y_all[tr_mask]
    if y_tr.min() == y_tr.max():
        probs = [float(y_tr[0])] * len(te_idx)
        return {"indices": te_idx.tolist(), "probs": probs}

    X_all = df[FEATURE_COLS].to_numpy(dtype=np.float64)
    X_all = np.where(np.isfinite(X_all), X_all, np.nan)
    X_tr = X_all[tr_mask]
    X_te = X_all[te_idx]

    clf = make_model(model_id, n_jobs=1)
    clf.fit(X_tr, y_tr)
    p = clf.predict_proba(X_te)[:, 1]
    # Round to 5 decimal places for clean deterministic cross-CPU/OS hashing
    probs = [round(float(v), 5) for v in p]
    return {"indices": te_idx.tolist(), "probs": probs}


def simulate_portfolio(
    df: pd.DataFrame,
    exit_col: str,
    ret_col: str,
    fund_col: str,
    start_equity: float = 1000.0,
    equity_util: float = EQUITY_UTIL,
    max_open: int = MAX_OPEN,
    fee_delta_pct: float = 0.0,
    exclude_symbols: set | None = None,
    exchange_filters: dict | None = None,
    return_trades: bool = False,
) -> dict:
    """
    Realistic concurrent-slot compounding simulation.
    When exchange_filters is provided, enforces exact Binance fapi lot sizes (stepSize, minQty, minNotional)
    and tracks exact realized USDC stake after rounding down to stepSize!
    """
    pos_frac = equity_util / max_open
    if df is None or len(df) == 0:
        out = {
            "trades": 0, "skipped_lot": 0, "wr": 0.0, "cum_net": 0.0, "end_equity": round(start_equity, 2),
            "pf": 0.0, "max_dd": 0.0, "funding_pct_sum": 0.0,
            "long_trades": 0, "long_wr": 0.0, "long_pnl_pct": 0.0,
            "short_trades": 0, "short_wr": 0.0, "short_pnl_pct": 0.0,
        }
        if return_trades:
            out["taken_trades"] = []
        return out

    sdf = df.sort_values(["entry_time_ms", "symbol"])
    equity = float(start_equity)
    peak = equity
    max_dd = 0.0
    active = []
    taken = []
    skipped_lot = 0

    sym_arr = sdf["symbol"].values
    tin_arr = sdf["entry_time_ms"].values
    tex_arr = sdf[exit_col].values
    ret_arr = sdf[ret_col].values
    fun_arr = sdf[fund_col].values
    dir_arr = sdf["direction"].values
    px_arr = sdf["entry_px"].values
    sl_arr = sdf["sl_pct"].values
    tp_arr = sdf["tp_pct"].values

    for i in range(len(sdf)):
        t_in = int(tin_arr[i])
        closing = [a for a in active if a[0] <= t_in]
        if closing:
            closing.sort(key=lambda x: x[0])
            active = [a for a in active if a[0] > t_in]
            for ex_t, sym_c, stake_c, ret_c, d_c, f_c in closing:
                equity += stake_c * (ret_c / 100.0)
                if equity > peak:
                    peak = equity
                dd = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
                if dd > max_dd:
                    max_dd = dd

        sym = str(sym_arr[i])
        if exclude_symbols and sym in exclude_symbols:
            continue
        if len(active) >= max_open:
            continue
        if any(a[1] == sym for a in active):
            continue

        target_stake = equity * pos_frac
        entry_px = float(px_arr[i])
        actual_stake = target_stake

        if exchange_filters is not None:
            flt = exchange_filters.get(sym, {})
            step = float(flt.get("stepSize", 0.0))
            min_qty = float(flt.get("minQty", 0.0))
            min_not = float(flt.get("minNotional", 5.0))
            if sym == "ETHUSDC":
                min_not = max(min_not, 20.0)
            if target_stake < min_not or entry_px <= 0:
                skipped_lot += 1
                continue
            raw_qty = target_stake / entry_px
            if step > 0:
                qty = math.floor(raw_qty / step + 1e-12) * step
            else:
                qty = raw_qty
            if qty < min_qty or (qty * entry_px) < min_not:
                skipped_lot += 1
                continue
            actual_stake = qty * entry_px

        ret_pct = float(ret_arr[i]) + fee_delta_pct
        fund_pct = float(fun_arr[i])
        d_val = int(dir_arr[i])
        ex_ms = int(tex_arr[i])
        active.append((ex_ms, sym, actual_stake, ret_pct, d_val, fund_pct))
        # Record equity-normalized return for accurate long/short & bootstrap attribution
        eq_ret_pct = (actual_stake / max(equity, 1e-9)) * ret_pct
        taken.append((ret_pct, d_val, fund_pct, sym, t_in, ex_ms, entry_px, float(sl_arr[i]), float(tp_arr[i]), actual_stake, eq_ret_pct))

    for ex_t, sym_c, stake_c, ret_c, d_c, f_c in sorted(active, key=lambda x: x[0]):
        equity += stake_c * (ret_c / 100.0)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    n = len(taken)
    if n == 0:
        out = {
            "trades": 0, "skipped_lot": skipped_lot, "wr": 0.0, "cum_net": 0.0, "end_equity": round(start_equity, 2),
            "pf": 0.0, "max_dd": 0.0, "funding_pct_sum": 0.0,
            "long_trades": 0, "long_wr": 0.0, "long_pnl_pct": 0.0,
            "short_trades": 0, "short_wr": 0.0, "short_pnl_pct": 0.0,
        }
        if return_trades:
            out["taken_trades"] = []
        return out

    rets = np.array([t[0] for t in taken], dtype=float)
    dirs = np.array([t[1] for t in taken], dtype=int)
    funs = np.array([t[2] for t in taken], dtype=float)
    eq_rets = np.array([t[10] for t in taken], dtype=float)

    wins = rets[rets > 0]
    losses = rets[rets < 0]
    wr = float((rets > 0).mean() * 100.0)
    gw = float(wins.sum()) if len(wins) else 0.0
    gl = float(abs(losses.sum())) if len(losses) else 0.0
    pf = (gw / gl) if gl > 1e-9 else (10.0 if gw > 0 else 0.0)
    cum_net = (equity / start_equity - 1.0) * 100.0

    l_mask = dirs == 1
    s_mask = dirs == -1
    l_rets = rets[l_mask]
    s_rets = rets[s_mask]

    out = {
        "trades": n,
        "skipped_lot": skipped_lot,
        "wr": round(wr, 2),
        "cum_net": round(cum_net, 2),
        "end_equity": round(equity, 2),
        "pf": round(pf, 3),
        "max_dd": round(max_dd, 2),
        "funding_pct_sum": round(float(funs.sum() * pos_frac), 2),
        "long_trades": int(l_mask.sum()),
        "long_wr": round(float((l_rets > 0).mean() * 100.0), 2) if len(l_rets) else 0.0,
        "long_pnl_pct": round(float(eq_rets[l_mask].sum()), 2) if len(l_rets) else 0.0,
        "short_trades": int(s_mask.sum()),
        "short_wr": round(float((s_rets > 0).mean() * 100.0), 2) if len(s_rets) else 0.0,
        "short_pnl_pct": round(float(eq_rets[s_mask].sum()), 2) if len(s_rets) else 0.0,
    }
    if return_trades:
        out["taken_trades"] = [
            {
                "symbol": t[3], "direction": t[1], "entry_time_ms": t[4], "exit_time_ms": t[5],
                "entry_px": t[6], "sl_pct": t[7], "tp_pct": t[8], "net_ret": round(t[0], 4),
                "fund_pct": round(t[2], 4), "stake_usdc": round(t[9], 2), "eq_ret_pct": round(t[10], 4),
            }
            for t in taken
        ]
    return out


def val_score(m: dict) -> float:
    if m["trades"] < 15:
        return -999.0
    dd = max(m["max_dd"], 8.0)
    if m["cum_net"] > 0:
        return float(m["cum_net"] * min(m["pf"], 3.0) / dd)
    return float(m["cum_net"] / dd)


def bootstrap_trades(eq_rets_pct: np.ndarray, trade_rets_pct: np.ndarray, n_boot: int = 5000, seed: int = 42) -> dict:
    """Bootstrap over realized equity-weighted trade returns (exact for both 5-slot and 3-slot live-lot sims)."""
    if len(eq_rets_pct) < 5:
        return {"n": int(len(eq_rets_pct)), "net_median": 0.0, "net_ci95": [0.0, 0.0], "pf_ci95": [0.0, 0.0], "prob_positive": 0.0}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(eq_rets_pct), size=(n_boot, len(eq_rets_pct)))
    samp_eq = eq_rets_pct[idx]
    samp_tr = trade_rets_pct[idx]
    eq = np.prod(1.0 + samp_eq / 100.0, axis=1)
    nets = (eq - 1.0) * 100.0
    gw = np.sum(np.where(samp_tr > 0, samp_tr, 0.0), axis=1)
    gl = np.sum(np.where(samp_tr < 0, -samp_tr, 0.0), axis=1)
    pfs = np.where(gl > 1e-9, gw / gl, np.where(gw > 0, 10.0, 0.0))
    return {
        "n": int(len(eq_rets_pct)),
        "net_median": round(float(np.median(nets)), 2),
        "net_ci95": [round(float(np.percentile(nets, 2.5)), 2), round(float(np.percentile(nets, 97.5)), 2)],
        "pf_ci95": [round(float(np.percentile(pfs, 2.5)), 3), round(float(np.percentile(pfs, 97.5)), 3)],
        "prob_positive": round(float((nets > 0).mean() * 100.0), 1),
    }
