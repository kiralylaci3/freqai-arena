#!/usr/bin/env python3
"""Stage 1: Build strictly causal 1h market/coin context & gate features for Futures (39) and Spot (31).
NO lookahead: daily EMAs use strictly closed UTC daily candles before the current bar's UTC day.
"""
import argparse
import pathlib
import sys
import time
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import a4lib as A


def compute_adx14(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    adx = np.full(n, np.nan, dtype=float)
    if n < period * 2 + 2:
        return adx
    up = np.diff(high, prepend=high[0])
    dn = -np.diff(low, prepend=low[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pc = np.roll(close, 1)
    pc[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - pc), np.abs(low - pc)))
    alpha = 1.0 / period
    atr = pd.Series(tr).ewm(alpha=alpha, adjust=False).mean().values
    pdi = 100.0 * pd.Series(pdm).ewm(alpha=alpha, adjust=False).mean().values / np.where(atr > 1e-12, atr, np.nan)
    mdi = 100.0 * pd.Series(mdm).ewm(alpha=alpha, adjust=False).mean().values / np.where(atr > 1e-12, atr, np.nan)
    dx = 100.0 * np.abs(pdi - mdi) / np.where((pdi + mdi) > 1e-12, (pdi + mdi), np.nan)
    adx = pd.Series(dx).ewm(alpha=alpha, adjust=False).mean().values
    return adx


def compute_rsi(close: np.ndarray, period: int) -> np.ndarray:
    s = pd.Series(close)
    d = s.diff()
    gain = d.clip(lower=0.0)
    loss = (-d).clip(lower=0.0)
    ag = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    al = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = ag / al.replace(0.0, np.nan)
    return (100.0 - 100.0 / (1.0 + rs)).fillna(50.0).values


def build_causal_daily_ema(df_sym: pd.DataFrame, span: int) -> tuple[np.ndarray, np.ndarray]:
    """Return (above_ema_bool, dist_pct) aligned to 1h rows using STRICTLY previous closed UTC day."""
    ct = df_sym["close_time"].values.astype(np.int64)
    day_id = ct // A.DAY
    # Group by UTC day and take last close of each day
    daily = df_sym.assign(_day=day_id).groupby("_day", sort=True)["close"].last()
    d_ema = daily.ewm(span=span, adjust=False).mean()
    # Shift by 1 day so any 1h bar on day D only sees day D-1's closed close and EMA!
    d_prev_close = daily.shift(1)
    d_prev_ema = d_ema.shift(1)
    above = (d_prev_close > d_prev_ema).reindex(day_id).fillna(False).values.astype(bool)
    dist = ((d_prev_close / d_prev_ema - 1.0) * 100.0).reindex(day_id).fillna(0.0).values.astype(float)
    return above, dist


def build_btc_context() -> pd.DataFrame:
    """Build BTC daily EMA50 (causal) + BTC 1h ADX14 context keyed by close_time."""
    fut = pd.read_parquet(A.FT20_DIR / "data" / "features_1h.parquet", columns=["symbol", "close_time", "close"])
    btc = fut[fut["symbol"] == "BTCUSDC"].sort_values("close_time").reset_index(drop=True)
    above50, dist50 = build_causal_daily_ema(btc, 50)
    btc_reg = pd.read_parquet(A.A3 / "btc_regime_1h.parquet")[["close_time", "adx14", "ema50_slope_24h", "trend"]]
    ctx = pd.DataFrame({
        "close_time": btc["close_time"].values.astype(np.int64),
        "btc_dema50_up": above50,
        "btc_dema50_dist": np.round(dist50, 4),
    })
    ctx = ctx.merge(btc_reg, on="close_time", how="left")
    ctx["btc_adx14"] = ctx["adx14"].fillna(0.0).astype(float)
    ctx["btc_adx25"] = (ctx["btc_adx14"] >= 25.0)
    return ctx[["close_time", "btc_dema50_up", "btc_dema50_dist", "btc_adx14", "btc_adx25"]]


def enrich_universe(feat_path: pathlib.Path, btc_ctx: pd.DataFrame, is_futures: bool, smoke: bool = False) -> pd.DataFrame:
    df = pd.read_parquet(feat_path)
    syms = sorted(df["symbol"].unique())
    if smoke:
        syms = syms[:3]
        df = df[df["symbol"].isin(syms)].copy()
    parts = []
    for sym in syms:
        m = df[df["symbol"] == sym].sort_values("close_time").reset_index(drop=True)
        h = m["high"].values.astype(float)
        l = m["low"].values.astype(float)
        c = m["close"].values.astype(float)
        ct = m["close_time"].values.astype(np.int64)
        coin_adx = compute_adx14(h, l, c, 14)
        rsi2 = compute_rsi(c, 2)
        c_1d_up, c_1d_dist = build_causal_daily_ema(m[["close_time", "close"]], 20)
        # Volatility contraction ratio: 12h mean ATR / 72h median ATR (causal)
        atr_s = pd.Series(m["atr_1h_pct"].values.astype(float))
        atr12 = atr_s.rolling(12, min_periods=6).mean()
        atr72 = atr_s.rolling(72, min_periods=24).median()
        atr_ratio = (atr12 / atr72.replace(0.0, np.nan)).fillna(1.0).values
        # Rolling structure levels (strictly shifted by 1 bar -> causal!)
        hi48_prev = pd.Series(h).rolling(48, min_periods=24).max().shift(1).values
        lo24_prev = pd.Series(l).rolling(24, min_periods=12).min().shift(1).values
        lo72_prev = pd.Series(l).rolling(72, min_periods=36).min().shift(1).values
        # Funding rate (causal: last funding <= close_time)
        fund_bps = np.zeros(len(m), dtype=float)
        if is_futures:
            fp = A.FT20_DIR / "data" / f"{sym}_funding.npz"
            if fp.exists():
                z = np.load(fp)
                ft = z["funding_time"].astype(np.int64)
                fr = z["funding_rate"].astype(float)
                if len(ft) > 0:
                    pos = np.searchsorted(ft, ct, side="right") - 1
                    valid = pos >= 0
                    fund_bps[valid] = fr[pos[valid]] * 10000.0  # in bps (1 bps = 0.01% = 0.0001)
        out = pd.DataFrame({
            "symbol": sym,
            "close_time": ct,
            "coin_adx14": np.round(np.nan_to_num(coin_adx, nan=0.0), 3),
            "rsi2_1h": np.round(rsi2, 2),
            "coin_1d_up": c_1d_up,
            "coin_1d_ema20_dist": np.round(c_1d_dist, 4),
            "coin_htf_up": (m["ema_spread_4h"].values > 0) & c_1d_up,
            "atr_ratio_12_72": np.round(atr_ratio, 4),
            "hi48_prev": hi48_prev,
            "lo24_prev": lo24_prev,
            "lo72_prev": lo72_prev,
            "fund_last_bps": np.round(fund_bps, 4),
            "funding_low": fund_bps <= 1.0,    # <= 0.01% (normal/negative, not crowded longs)
            "funding_neg": fund_bps <= 0.0,    # <= 0.0%
            "vol_confirm": m["vol_ratio_1h"].values >= 1.25,
        })
        parts.append(out)
    res = pd.concat(parts, ignore_index=True)
    res = res.merge(btc_ctx, on="close_time", how="left")
    res["btc_dema50_up"] = res["btc_dema50_up"].fillna(False).astype(bool)
    res["btc_dema50_dist"] = res["btc_dema50_dist"].fillna(0.0).astype(float)
    res["btc_adx14"] = res["btc_adx14"].fillna(0.0).astype(float)
    res["btc_adx25"] = res["btc_adx25"].fillna(False).astype(bool)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    out_dir = A.A4 / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    A.log(f"[Stage 1] Building causal context (smoke={args.smoke})...")
    btc_ctx = build_btc_context()
    btc_ctx.to_parquet(out_dir / "btc_context_1h.parquet", index=False)
    fut_ctx = enrich_universe(A.FT20_DIR / "data" / "features_1h.parquet", btc_ctx, is_futures=True, smoke=args.smoke)
    fut_ctx.to_parquet(out_dir / "context_futures_1h.parquet", index=False)
    sp_ctx = enrich_universe(A.SP_DIR / "spot_features_1h.parquet", btc_ctx, is_futures=False, smoke=args.smoke)
    sp_ctx.to_parquet(out_dir / "context_spot_1h.parquet", index=False)
    A.log(f"[Stage 1] Done in {time.time()-t0:.1f}s: fut={fut_ctx.shape}, spot={sp_ctx.shape}")


if __name__ == "__main__":
    main()
