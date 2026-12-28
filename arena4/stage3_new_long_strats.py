#!/usr/bin/env python3
"""Stage 3: 10 diverse, low-parameter LONG-ONLY strategies + 4 Exit Modes on Futures (39) and Spot (31),
plus random-entry long pools for all 4 exit modes so significance p-values are exact for every exit!
All parameters are fixed ahead of evaluation (no peeking / overfitting).
"""
import argparse
import concurrent.futures
import pathlib
import sys
import time
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import a4lib as A

NEW_LONG_STRATS = [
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
]


def generate_long_signals(m: pd.DataFrame, is_futures: bool) -> dict[str, np.ndarray]:
    """Return dict[strat_name -> bool array of length len(m)] using strictly causal columns."""
    c = m["close"].values.astype(float)
    o = m["open"].values.astype(float)
    l = m["low"].values.astype(float)
    pc = np.roll(c, 1); pc[0] = c[0]

    donch_hi_prev = np.roll(m["donch_hi20"].values.astype(float), 1); donch_hi_prev[0] = np.nan
    bb_w_prev = np.roll(m["bb_width_pct"].values.astype(float), 1); bb_w_prev[0] = np.nan
    bb_q25_prev = np.roll(m["bb_width_q25"].values.astype(float), 1); bb_q25_prev[0] = np.nan
    macd_h = m["macd_hist"].values.astype(float)
    macd_h_prev = np.roll(macd_h, 1); macd_h_prev[0] = 0.0
    vwap = m["vwap_24h"].values.astype(float)
    vwap_prev = np.roll(vwap, 1); vwap_prev[0] = np.nan
    z48 = m["zscore_48"].values.astype(float)
    z48_prev = np.roll(z48, 1); z48_prev[0] = 0.0

    rsi1 = m["rsi_1h"].values.astype(float)
    rsi2 = m["rsi2_1h"].values.astype(float)
    ema20 = m["ema20_1h"].values.astype(float)
    ema_sp1 = m["ema_spread_1h"].values.astype(float)
    ema_sp4 = m["ema_spread_4h"].values.astype(float)
    px_e20 = m["px_vs_ema20_1h"].values.astype(float)
    e20_sl = m["ema20_slope_1h"].values.astype(float)
    vol_r = m["vol_ratio_1h"].values.astype(float)
    vol_s24 = m["vol_surge_24h"].values.astype(float)
    lwick = m["lwick"].values.astype(float)
    body = m["body_pct"].values.astype(float)
    rs24 = m["rs_btc_24h"].values.astype(float)
    rs72 = m["rs_btc_72h"].values.astype(float)
    cs24 = m["cs_rank_ret_24h"].values.astype(float)
    cs72 = m["cs_rank_ret_72h"].values.astype(float)
    coin_adx = m["coin_adx14"].values.astype(float)
    coin_htf = m["coin_htf_up"].values.astype(bool)
    atr_rat = m["atr_ratio_12_72"].values.astype(float)
    hi48 = m["hi48_prev"].values.astype(float)
    lo24 = m["lo24_prev"].values.astype(float)
    lo72 = m["lo72_prev"].values.astype(float)
    btc_up = m["btc_dema50_up"].values.astype(bool)
    fund_bps = m["fund_last_bps"].values.astype(float)

    sigs = {}
    # L01: Turtle / Donchian 20h breakout with HTF trend & volume confirmation
    sigs["L01_donchian_trend"] = (
        (c > donch_hi_prev) & coin_htf & (vol_r >= 1.2) & (rsi1 >= 52.0) & (rsi1 <= 75.0)
    )
    # L02: Cross-sectional momentum rotation (top RS leaders vs BTC on mild pullback)
    sigs["L02_mom_rotation_btc"] = (
        (cs24 >= 0.80) & (cs72 >= 0.75) & (rs24 > 1.0) & (ema_sp1 > 0.0) &
        (px_e20 >= -0.5) & (px_e20 <= 1.5) & (c > o)
    )
    # L03: Larry Connors RSI-2 dip buy in HTF uptrend
    sigs["L03_rsi2_uptrend_dip"] = (
        coin_htf & (rsi2 < 15.0) & ((c > o) | (lwick > 0.35)) & (rsi1 < 55.0)
    )
    # L04: Bollinger Squeeze Breakout
    sigs["L04_bb_squeeze_bo"] = (
        (bb_w_prev <= bb_q25_prev) & (c > m["bb_upper"].values.astype(float)) &
        (vol_r >= 1.4) & (ema_sp4 > 0.0)
    )
    # L05: Volatility Contraction Pattern (VCP) Breakout near 48h high
    sigs["L05_vcp_breakout"] = (
        (atr_rat < 0.78) & (c >= 0.995 * hi48) & (vol_r >= 1.45) & (ema_sp1 > 0.0) & (c > o)
    )
    # L06: Pullback to EMA20 in strong uptrend
    sigs["L06_ema20_strong_pullback"] = (
        (ema_sp4 > 0.5) & (e20_sl > 0.12) & (l <= ema20 * 1.003) &
        (c > ema20) & (body > 0.15) & (rsi1 >= 42.0) & (rsi1 <= 62.0)
    )
    # L07: MACD Histogram + Coin ADX Trend-Following
    sigs["L07_macd_adx_trend"] = (
        (coin_adx >= 25.0) & (macd_h_prev <= 0.0) & (macd_h > 0.0) &
        (ema_sp1 > 0.0) & (ema_sp4 > 0.0)
    )
    # L08: Contrarian Funding-Squeeze VWAP Reclaim (Futures: neg funding; Spot: oversold z<-1.2 VWAP reclaim)
    if is_futures:
        sigs["L08_funding_squeeze_long"] = (
            (fund_bps <= -0.5) & (c > vwap) & (pc <= vwap_prev) & (m["rsi_1h_delta"].values > 2.5)
        )
    else:
        sigs["L08_funding_squeeze_long"] = (
            (z48_prev < -1.2) & (c > vwap) & (pc <= vwap_prev) & (m["rsi_1h_delta"].values > 3.0)
        )
    # L09: Higher-Low Structure + Z-score Reclaim above EMA20
    sigs["L09_higher_low_reclaim"] = (
        (lo24 > lo72 * 1.005) & (z48_prev < -0.8) & (z48 > -0.4) &
        (c > ema20) & (vol_r >= 1.1) & (ema_sp4 > 0.0)
    )
    # L10: Relative Strength Leader 48h Breakout in BTC Bull Regime
    sigs["L10_rs_breakout_leader"] = (
        btc_up & (rs72 > 2.0) & (cs72 >= 0.85) & (c > hi48) & (vol_s24 >= 1.2)
    )
    # Clean NaNs
    return {k: np.nan_to_num(v, nan=False).astype(bool) for k, v in sigs.items()}


def _process_symbol(args):
    sym, is_futures, smoke = args
    if is_futures:
        feat_p = A.FT20_DIR / "data" / "features_1h.parquet"
        ctx_p = A.A4 / "data" / "context_futures_1h.parquet"
        cost_rt = A.FUT_COST_RT
        z1 = np.load(A.FT20_DIR / "data" / f"{sym}_1m.npz")
        ct1 = z1["close_time"].astype(np.int64); c1 = z1["close"].astype(float); h1 = z1["high"].astype(float); l1 = z1["low"].astype(float)
        fp = A.FT20_DIR / "data" / f"{sym}_funding.npz"
        if fp.exists():
            zf = np.load(fp)
            ft = zf["funding_time"].astype(np.int64); fr = zf["funding_rate"].astype(float)
        else:
            ft = np.zeros(0, dtype=np.int64); fr = np.zeros(0, dtype=float)
    else:
        feat_p = A.SP_DIR / "spot_features_1h.parquet"
        ctx_p = A.A4 / "data" / "context_spot_1h.parquet"
        cost_rt = A.SPOT_COST_RT
        z1 = np.load(A.SP_DIR / "spot_1m_arrays.npz")
        ct1 = z1[f"{sym}|ct"].astype(np.int64); c1 = z1[f"{sym}|c"].astype(float)
        h1 = z1[f"{sym}|h"].astype(float); l1 = z1[f"{sym}|l"].astype(float)
        ft = np.zeros(0, dtype=np.int64); fr = np.zeros(0, dtype=float)

    f_df = pd.read_parquet(feat_p, filters=[("symbol", "==", sym)]).sort_values("close_time").reset_index(drop=True)
    c_df = pd.read_parquet(ctx_p, filters=[("symbol", "==", sym)]).sort_values("close_time").reset_index(drop=True)
    m = f_df.merge(c_df.drop(columns=["symbol"]), on="close_time", how="inner")
    if len(m) < 100:
        return sym, [], []

    idx_map = {int(t): i for i, t in enumerate(ct1)}
    sigs = generate_long_signals(m, is_futures=is_futures)

    # Deduplicate 1m simulations across strategies firing on the same bar i!
    bar_eval_cache = {}
    strat_rows = []
    for sname, mask in sigs.items():
        idxs = np.nonzero(mask)[0]
        last_i = -999
        for i in idxs:
            if i - last_i < 6:
                continue
            ct = int(m.close_time.values[i])
            idx1 = idx_map.get(ct)
            if idx1 is None:
                continue
            atr_val = float(m.atr_1h_pct.values[i])
            if not np.isfinite(atr_val) or atr_val <= 0.1:
                continue
            sl_pct = float(np.clip(A.ft20.SL_ATR_MULT * atr_val, A.ft20.SL_MIN_PCT, A.ft20.SL_MAX_PCT))
            tp_pct = float(np.clip(A.ft20.TP_ATR_MULT * atr_val, 2.0 * A.ft20.SL_MIN_PCT, 2.0 * A.ft20.SL_MAX_PCT))
            if i not in bar_eval_cache:
                bar_eval_cache[i] = A.eval_1m_long_4modes(c1, h1, l1, ct1, ft, fr, idx1, sl_pct, cost_rt)
            ev = bar_eval_cache[i]
            if ev is None:
                continue
            last_i = i
            r = m.iloc[i]
            row = {
                "symbol": sym,
                "strategy": sname,
                "entry_time_ms": ct,
                "entry_px": float(c1[idx1]),
                "direction": 1.0,
                "atr_1h_pct": atr_val, "sl_pct": sl_pct, "tp_pct": tp_pct,
                "rsi_1h": float(r.rsi_1h), "rsi_1h_delta": float(r.rsi_1h_delta), "rsi_15m": float(r.rsi_15m),
                "ema_spread_1h": float(r.ema_spread_1h), "px_vs_ema20_1h": float(r.px_vs_ema20_1h),
                "ema20_slope_1h": float(r.ema20_slope_1h), "ema_spread_4h": float(r.ema_spread_4h),
                "vol_ratio_1h": float(r.vol_ratio_1h), "vol_surge_24h": float(r.vol_surge_24h),
                "bb_width_pct": float(r.bb_width_pct), "zscore_48": float(r.zscore_48),
                "vwap_dist_pct": float(r.vwap_dist_pct), "macd_hist_norm": float(r.macd_hist_norm),
                "wick_rej_dir": float(r.lwick), "body_dir_pct": float(r.body_pct),
                "rs_btc_4h": float(r.rs_btc_4h), "rs_btc_24h": float(r.rs_btc_24h), "rs_btc_72h": float(r.rs_btc_72h),
                "dir_cs_ret4": float(r.cs_rank_ret_4h), "dir_cs_ret24": float(r.cs_rank_ret_24h),
                "dir_cs_ret72": float(r.cs_rank_ret_72h), "dir_cs_rsi": float(r.cs_rank_rsi_1h),
                "btc_regime_aligned": float(r.btc_regime),
                # Extra causal long features & gates
                "btc_dema50_up": bool(r.btc_dema50_up),
                "btc_dema50_dist": float(r.btc_dema50_dist),
                "btc_adx14": float(r.btc_adx14),
                "btc_adx25": bool(r.btc_adx25),
                "coin_adx14": float(r.coin_adx14),
                "coin_htf_up": bool(r.coin_htf_up),
                "coin_1d_ema20_dist": float(r.coin_1d_ema20_dist),
                "fund_last_bps": float(r.fund_last_bps),
                "funding_low": bool(r.funding_low),
                "funding_neg": bool(r.funding_neg),
                "vol_confirm": bool(r.vol_confirm),
            }
            for em in A.EXITS_4:
                ex_ms, gr, fu, net = ev[em]
                row[f"exit_time_{em}"] = ex_ms
                row[f"net_{em}"] = net
            strat_rows.append(row)

    # Random-entry long pool (sample every 6th bar, or 24th bar in smoke mode)
    step_rand = 24 if smoke else 6
    rand_rows = []
    for i in range(100, len(m) - 10, step_rand):
        ct = int(m.close_time.values[i])
        idx1 = idx_map.get(ct)
        if idx1 is None:
            continue
        atr_val = float(m.atr_1h_pct.values[i])
        if not np.isfinite(atr_val) or atr_val <= 0.1:
            continue
        sl_pct = float(np.clip(A.ft20.SL_ATR_MULT * atr_val, A.ft20.SL_MIN_PCT, A.ft20.SL_MAX_PCT))
        if i in bar_eval_cache:
            ev = bar_eval_cache[i]
        else:
            ev = A.eval_1m_long_4modes(c1, h1, l1, ct1, ft, fr, idx1, sl_pct, cost_rt)
        if ev is None:
            continue
        rr = {"symbol": sym, "entry_time_ms": ct}
        for em in A.EXITS_4:
            rr[f"net_{em}"] = ev[em][3]
        rand_rows.append(rr)

    return sym, strat_rows, rand_rows


def run_universe(is_futures: bool, smoke: bool, workers: int):
    uname = "futures" if is_futures else "spot"
    ctx_p = A.A4 / "data" / f"context_{uname}_1h.parquet"
    syms = sorted(pd.read_parquet(ctx_p, columns=["symbol"])["symbol"].unique())
    t0 = time.time()
    all_strat = []
    all_rand = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
        for sym, srows, rrows in ex.map(_process_symbol, [(s, is_futures, smoke) for s in syms]):
            all_strat.extend(srows)
            all_rand.extend(rrows)
    df_s = pd.DataFrame(all_strat).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    df_r = pd.DataFrame(all_rand).sort_values(["symbol", "entry_time_ms"]).reset_index(drop=True)
    out_dir = A.A4 / "stage3"
    df_s.to_parquet(out_dir / f"new_long_{uname}_extract.parquet", index=False)
    df_r.to_parquet(out_dir / f"rand_{uname}_long.parquet", index=False)
    counts = df_s["strategy"].value_counts().to_dict() if len(df_s) else {}
    A.log(f"[Stage 3] {uname}: {len(df_s)} signals, {len(df_r)} random-pool rows in {time.time()-t0:.1f}s | counts={counts}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    (A.A4 / "stage3").mkdir(parents=True, exist_ok=True)
    run_universe(is_futures=True, smoke=args.smoke, workers=args.workers)
    run_universe(is_futures=False, smoke=args.smoke, workers=args.workers)


if __name__ == "__main__":
    main()
