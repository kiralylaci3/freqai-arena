"""
split_system_common.py — Shared causal indicators, sideways-market filter, and LONG rule scoring
used by GrokArenaFuturesGenericV1 (SHORT), GrokArenaSpotGenericV1 (LONG), ftdash_rsi.py,
and weekly_arena_retest.py so live trading, dashboards, and backtests have 100% parity.
"""
from __future__ import annotations

import pathlib
from typing import Any

import numpy as np
import pandas as pd

DAY_MS = 86_400_000

SHORT_WINNER_PATH = pathlib.Path.home() / "freqtrade" / "arena" / "active_winner_short.json"
LONG_WINNER_PATH = pathlib.Path.home() / "freqtrade" / "arena" / "active_winner_long.json"
LEGACY_WINNER_PATH = pathlib.Path.home() / "freqtrade" / "arena" / "active_winner_futures.json"

DEFAULT_SIDEWAYS_CFG: dict[str, Any] = {
    "mode": "btc_or_coin",
    "btc_adx14_min": 20.0,
    "coin_adx14_min": 25.0,
}

LONG_RULE_STRATS = {
    "L01_donchian_trend",
    "L02_mom_rotation_btc",
    "L03_rsi2_uptrend_dip",
    "L04_bb_squeeze_bo",
    "L05_vcp_breakout",
    "L06_ema20_strong_pullback",
    "L07_macd_adx_trend",
    "L08_funding_squeeze_long",
    "L09_higher_low_reclaim",
    "L10_rs_breakout_leader",
}


def compute_adx14(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Strictly causal Wilder ADX14 (matches arena4/stage1_context.py)."""
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    n = len(c)
    adx = np.full(n, np.nan, dtype=np.float64)
    if n < period * 2 + 2:
        return adx
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    pdm = np.where((up > dn) & (up > 0.0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0.0), dn, 0.0)
    pc = np.roll(c, 1)
    pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    alpha = 1.0 / period
    atr = pd.Series(tr).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=np.float64)
    pdi = 100.0 * pd.Series(pdm).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=np.float64) / np.where(atr > 1e-12, atr, np.nan)
    mdi = 100.0 * pd.Series(mdm).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=np.float64) / np.where(atr > 1e-12, atr, np.nan)
    dx = 100.0 * np.abs(pdi - mdi) / np.where((pdi + mdi) > 1e-12, (pdi + mdi), np.nan)
    adx = pd.Series(dx).ewm(alpha=alpha, adjust=False).mean().to_numpy(dtype=np.float64)
    return adx


def compute_rsi(close: np.ndarray, period: int) -> np.ndarray:
    s = pd.Series(np.asarray(close, dtype=np.float64))
    d = s.diff()
    gain = d.clip(lower=0.0)
    loss = (-d).clip(lower=0.0)
    ag = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    al = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = ag / al.replace(0.0, np.nan)
    return (100.0 - 100.0 / (1.0 + rs)).fillna(50.0).to_numpy(dtype=np.float64)


def sideways_ok(btc_adx14: Any, coin_adx14: Any, cfg: dict[str, Any] | None = None) -> Any:
    """Return True where market is NOT sideways (entries allowed).
    Default: block when btc_adx14 < 20 AND coin_adx14 < 25 (i.e. allow when btc>=20 OR coin>=25).
    """
    c = cfg or DEFAULT_SIDEWAYS_CFG
    mode = str(c.get("mode", "btc_or_coin"))
    bmin = float(c.get("btc_adx14_min", 20.0))
    cmin = float(c.get("coin_adx14_min", 25.0))
    b = np.nan_to_num(np.asarray(btc_adx14, dtype=np.float64), nan=0.0)
    k = np.nan_to_num(np.asarray(coin_adx14, dtype=np.float64), nan=0.0)
    if mode == "none":
        out = np.ones_like(b, dtype=bool)
    elif mode == "btc_only":
        out = b >= bmin
    elif mode == "coin_only":
        out = k >= cmin
    elif mode == "btc_and_coin":
        out = (b >= bmin) & (k >= cmin)
    else:  # "btc_or_coin"
        out = (b >= bmin) | (k >= cmin)
    if np.ndim(btc_adx14) == 0 and np.ndim(coin_adx14) == 0:
        return bool(out)
    return out


def compute_causal_daily_ema_from_1h(close_time_ms: np.ndarray, close: np.ndarray, span: int = 20) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal previous-UTC-day close > EMA(span) from 1h bars."""
    ct = np.asarray(close_time_ms, dtype=np.int64)
    c = np.asarray(close, dtype=np.float64)
    day_id = ct // DAY_MS
    tmp = pd.DataFrame({"_day": day_id, "close": c})
    daily = tmp.groupby("_day", sort=True)["close"].last()
    d_ema = daily.ewm(span=span, adjust=False).mean()
    d_prev_close = daily.shift(1)
    d_prev_ema = d_ema.shift(1)
    above = (d_prev_close > d_prev_ema).reindex(day_id).fillna(False).to_numpy(dtype=bool)
    dist = ((d_prev_close / d_prev_ema - 1.0) * 100.0).reindex(day_id).fillna(0.0).to_numpy(dtype=np.float64)
    return above, dist


def compute_causal_daily_ema_from_1d(df_1d: pd.DataFrame, span: int = 20) -> pd.DataFrame:
    """Strictly causal closed 1d candle EMA(span) table keyed by close_time (= open_time + 86400s)."""
    d1 = df_1d[["date", "close"]].copy()
    ts_ns = pd.to_datetime(d1["date"], utc=True).astype("int64")
    d1["close_time"] = (ts_ns // 1_000_000).astype(np.int64) + DAY_MS
    c = d1["close"].astype(np.float64)
    ema = c.ewm(span=span, adjust=False).mean()
    d1["coin_1d_up"] = (c > ema).astype(bool)
    d1["coin_1d_ema20_dist"] = ((c / ema - 1.0) * 100.0).fillna(0.0)
    return d1[["close_time", "coin_1d_up", "coin_1d_ema20_dist"]].sort_values("close_time")


def enrich_long_columns(df: pd.DataFrame, df_1d: pd.DataFrame | None = None) -> pd.DataFrame:
    """Add strictly causal coin_adx14, rsi2_1h, atr_ratio_12_72, hi48_prev, lo24_prev, lo72_prev, coin_1d_up, coin_htf_up."""
    h = df["high"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    df["coin_adx14"] = np.nan_to_num(compute_adx14(h, l, c, 14), nan=0.0)
    df["rsi2_1h"] = compute_rsi(c, 2)

    atr_s = pd.Series(df["atr_1h_pct"].to_numpy(dtype=np.float64))
    atr12 = atr_s.rolling(12, min_periods=6).mean()
    atr72 = atr_s.rolling(72, min_periods=24).median()
    df["atr_ratio_12_72"] = (atr12 / atr72.replace(0.0, np.nan)).fillna(1.0).to_numpy(dtype=np.float64)

    df["hi48_prev"] = pd.Series(h).rolling(48, min_periods=24).max().shift(1).to_numpy(dtype=np.float64)
    df["lo24_prev"] = pd.Series(l).rolling(24, min_periods=12).min().shift(1).to_numpy(dtype=np.float64)
    df["lo72_prev"] = pd.Series(l).rolling(72, min_periods=36).min().shift(1).to_numpy(dtype=np.float64)

    if df_1d is not None and len(df_1d) >= 25:
        d1_ref = compute_causal_daily_ema_from_1d(df_1d, span=20)
        df = pd.merge_asof(df.sort_values("close_time"), d1_ref, on="close_time", direction="backward")
        df["coin_1d_up"] = df["coin_1d_up"].fillna(False).astype(bool)
        df["coin_1d_ema20_dist"] = df["coin_1d_ema20_dist"].fillna(0.0).astype(np.float64)
    else:
        up, dist = compute_causal_daily_ema_from_1h(df["close_time"].to_numpy(dtype=np.int64), c, span=20)
        df["coin_1d_up"] = up
        df["coin_1d_ema20_dist"] = dist

    ema_sp4 = np.nan_to_num(df["ema_spread_4h"].to_numpy(dtype=np.float64), nan=-1.0)
    df["coin_htf_up"] = (ema_sp4 > 0.0) & df["coin_1d_up"].to_numpy(dtype=bool)
    return df


def generate_long_rule_mask(
    df: pd.DataFrame,
    strategy_id: str,
    rules_gate: str = "coin_htf_up",
    sideways_cfg: dict[str, Any] | None = None,
) -> np.ndarray:
    """Strictly causal boolean entry mask for LONG rule strategies (L01..L10)."""
    c = df["close"].to_numpy(dtype=np.float64)
    o = df["open"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    pc = np.roll(c, 1); pc[0] = c[0]

    ema_sp1 = df["ema_spread_1h"].to_numpy(dtype=np.float64)
    ema_sp4 = df["ema_spread_4h"].to_numpy(dtype=np.float64)
    vol_r = df["vol_ratio_1h"].to_numpy(dtype=np.float64)
    rsi1 = df["rsi_1h"].to_numpy(dtype=np.float64)
    coin_htf = df["coin_htf_up"].to_numpy(dtype=bool)
    coin_adx = df["coin_adx14"].to_numpy(dtype=np.float64)
    btc_adx = df["btc_adx14"].to_numpy(dtype=np.float64) if "btc_adx14" in df.columns else np.zeros(len(df))

    if strategy_id == "L05_vcp_breakout":
        atr_rat = df["atr_ratio_12_72"].to_numpy(dtype=np.float64)
        hi48 = df["hi48_prev"].to_numpy(dtype=np.float64)
        sig = (atr_rat < 0.78) & (c >= 0.995 * hi48) & (vol_r >= 1.45) & (ema_sp1 > 0.0) & (c > o)
    elif strategy_id == "L01_donchian_trend":
        donch_hi_prev = np.roll(df["donch_hi20"].to_numpy(dtype=np.float64), 1); donch_hi_prev[0] = np.nan
        sig = (c > donch_hi_prev) & coin_htf & (vol_r >= 1.2) & (rsi1 >= 52.0) & (rsi1 <= 75.0)
    elif strategy_id == "L03_rsi2_uptrend_dip":
        rsi2 = df["rsi2_1h"].to_numpy(dtype=np.float64)
        lwick = df["lwick"].to_numpy(dtype=np.float64)
        sig = coin_htf & (rsi2 < 15.0) & ((c > o) | (lwick > 0.35)) & (rsi1 < 55.0)
    elif strategy_id == "L04_bb_squeeze_bo":
        bb_w_prev = np.roll(df["bb_width_pct"].to_numpy(dtype=np.float64), 1); bb_w_prev[0] = np.nan
        bb_q25_prev = np.roll(df["bb_width_q25"].to_numpy(dtype=np.float64), 1); bb_q25_prev[0] = np.nan
        sig = (bb_w_prev <= bb_q25_prev) & (c > df["bb_upper"].to_numpy(dtype=np.float64)) & (vol_r >= 1.4) & (ema_sp4 > 0.0)
    elif strategy_id == "L06_ema20_strong_pullback":
        ema20 = df["ema20_1h"].to_numpy(dtype=np.float64)
        e20_sl = df["ema20_slope_1h"].to_numpy(dtype=np.float64)
        body = df["body_pct"].to_numpy(dtype=np.float64)
        sig = (ema_sp4 > 0.5) & (e20_sl > 0.12) & (l <= ema20 * 1.003) & (c > ema20) & (body > 0.15) & (rsi1 >= 42.0) & (rsi1 <= 62.0)
    elif strategy_id == "L07_macd_adx_trend":
        mh = df["macd_hist"].to_numpy(dtype=np.float64)
        mh_prev = np.roll(mh, 1); mh_prev[0] = 0.0
        sig = (coin_adx >= 25.0) & (mh_prev <= 0.0) & (mh > 0.0) & (ema_sp1 > 0.0) & (ema_sp4 > 0.0)
    elif strategy_id == "L09_higher_low_reclaim":
        lo24 = df["lo24_prev"].to_numpy(dtype=np.float64)
        lo72 = df["lo72_prev"].to_numpy(dtype=np.float64)
        z48 = df["zscore_48"].to_numpy(dtype=np.float64)
        z48_prev = np.roll(z48, 1); z48_prev[0] = 0.0
        ema20 = df["ema20_1h"].to_numpy(dtype=np.float64)
        sig = (lo24 > lo72 * 1.005) & (z48_prev < -0.8) & (z48 > -0.4) & (c > ema20) & (vol_r >= 1.1) & (ema_sp4 > 0.0)
    else:
        sig = np.zeros(len(df), dtype=bool)

    sig = np.nan_to_num(sig, nan=False).astype(bool)
    if rules_gate == "coin_htf_up":
        sig = sig & coin_htf
    sw = sideways_ok(btc_adx, coin_adx, sideways_cfg)
    return sig & sw


def compute_long_vcp_score(
    df: pd.DataFrame,
    strategy_id: str = "L05_vcp_breakout",
    rules_gate: str = "coin_htf_up",
    sideways_cfg: dict[str, Any] | None = None,
) -> np.ndarray:
    """Continuous 0..1 LONG readiness score for dashboard & tagging.
    - When ALL entry conditions (L05 + HTF + Sideways) pass -> [0.65, 0.95] (>= 0.60 threshold).
    - Otherwise -> [0.05, 0.58] reflecting partial condition alignment (strictly < 0.60).
    """
    n = len(df)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    o = df["open"].to_numpy(dtype=np.float64)
    ema_sp1 = np.nan_to_num(df["ema_spread_1h"].to_numpy(dtype=np.float64), nan=0.0)
    vol_r = np.nan_to_num(df["vol_ratio_1h"].to_numpy(dtype=np.float64), nan=0.0)
    atr_rat = np.nan_to_num(df["atr_ratio_12_72"].to_numpy(dtype=np.float64), nan=1.2)
    hi48 = df["hi48_prev"].to_numpy(dtype=np.float64)
    coin_htf = df["coin_htf_up"].to_numpy(dtype=bool)
    coin_adx = np.nan_to_num(df["coin_adx14"].to_numpy(dtype=np.float64), nan=0.0)
    btc_adx = np.nan_to_num(df["btc_adx14"].to_numpy(dtype=np.float64), nan=0.0) if "btc_adx14" in df.columns else np.zeros(n)

    sw = sideways_ok(btc_adx, coin_adx, sideways_cfg)
    ready = generate_long_rule_mask(df, strategy_id, rules_gate=rules_gate, sideways_cfg=sideways_cfg)

    # Smooth partial sub-scores (each in [0, 1])
    s_htf = coin_htf.astype(np.float64)
    s_sw = sw.astype(np.float64)
    s_ema = np.clip((ema_sp1 + 0.5) / 1.0, 0.0, 1.0)
    s_vcp = np.clip((1.05 - atr_rat) / (1.05 - 0.78), 0.0, 1.0)
    prox = np.where(np.isfinite(hi48) & (hi48 > 0), c / hi48, 0.0)
    s_hi = np.clip((prox - 0.94) / (0.995 - 0.94), 0.0, 1.0)
    s_vol = np.clip((vol_r - 0.6) / (1.45 - 0.6), 0.0, 1.0)
    s_grn = (c > o).astype(np.float64)

    raw = 0.24 * s_htf + 0.14 * s_sw + 0.14 * s_ema + 0.16 * s_vcp + 0.16 * s_hi + 0.10 * s_vol + 0.06 * s_grn
    partial = np.clip(0.08 + 0.50 * raw, 0.05, 0.58)

    # When fully triggered, boost into [0.66, 0.95] by breakout & volume strength
    boost = 0.66 + 0.15 * np.clip((vol_r - 1.45) / 1.5, 0.0, 1.0) + 0.14 * np.clip((0.78 - atr_rat) / 0.30, 0.0, 1.0)
    return np.round(np.where(ready, np.clip(boost, 0.65, 0.95), partial), 4)
