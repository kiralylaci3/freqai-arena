#!/usr/bin/env python3
"""Stage 2: Long-only variants of the existing 12 Arena strategies with causal gates.
- Futures (39 pairs): reuses precomputed arena2/preds/{s}__{em}.parquet (direction==1) across
  all 12 strategies x 3 exits x ML/rules x 10 gates.
- Spot (31 pairs): extracts & runs purged walk-forward CatBoost on 6 diverse Arena strategies
  (s03, s04, s05, s06, s08, s10) long-only with 0.20% RT spot cost, then tests across 6 gates.
"""
import argparse
import concurrent.futures
import json
import pathlib
import sys
import time
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import a4lib as A

FUT_GATES = [
    "nogate",
    "btc_dema50_up",
    "btc_dema50_dn",
    "btc_adx25",
    "btc_dema50_up_adx25",
    "coin_htf_up",
    "funding_low",
    "funding_neg",
    "vol_confirm",
    "combo_trend",
]
SPOT_GATES = [
    "nogate",
    "btc_dema50_up",
    "btc_dema50_dn",
    "btc_adx25",
    "btc_dema50_up_adx25",
    "coin_htf_up",
    "vol_confirm",
]
SPOT_EXISTING_STRATS = [
    "s03_ema_trend_pullback",
    "s04_donchian_breakout",
    "s05_bb_squeeze_breakout",
    "s06_rsi_mean_reversion",
    "s08_cs_momentum_leaders",
    "s10_supertrend_atr",
]


def apply_gate(df: pd.DataFrame, gate: str) -> pd.DataFrame:
    if gate == "nogate" or len(df) == 0:
        return df
    if gate == "btc_dema50_up":
        return df[df["btc_dema50_up"].values]
    if gate == "btc_dema50_dn":
        return df[~df["btc_dema50_up"].values]
    if gate == "btc_adx25":
        return df[df["btc_adx25"].values]
    if gate == "btc_dema50_up_adx25":
        return df[df["btc_dema50_up"].values & df["btc_adx25"].values]
    if gate == "coin_htf_up":
        return df[df["coin_htf_up"].values]
    if gate == "funding_low":
        return df[df["funding_low"].values]
    if gate == "funding_neg":
        return df[df["funding_neg"].values]
    if gate == "vol_confirm":
        return df[df["vol_confirm"].values]
    if gate == "combo_trend":
        return df[df["btc_dema50_up"].values & df["coin_htf_up"].values & df["funding_low"].values]
    raise ValueError(f"Unknown gate: {gate}")


def eval_futures_existing12(smoke: bool = False):
    ctx = pd.read_parquet(A.A4 / "data" / "context_futures_1h.parquet")
    ctx_cols = ["symbol", "close_time", "btc_dema50_up", "btc_adx25", "coin_htf_up", "funding_low", "funding_neg", "vol_confirm"]
    ctx = ctx[ctx_cols].rename(columns={"close_time": "entry_time_ms"})

    strats = A.STRATS_12[:2] if smoke else A.STRATS_12
    exits = ["be_trail"] if smoke else list(A.ft20.EXIT_MODES)
    ml_specs = [
        ("none_rules_only", None),
        ("catboost", 0.55),
        ("catboost", 0.60),
        ("catboost", 0.65),
        ("lightgbm", 0.60),
        ("catboost_reg", 0.20),
    ]
    if smoke:
        ml_specs = [("none_rules_only", None), ("catboost", 0.60)]
    gates = ["nogate", "btc_dema50_up", "coin_htf_up"] if smoke else FUT_GATES

    records = []
    sel_a, sel_b = A.PERIODS["selection"]
    chk_a, chk_b = A.PERIODS["check"]

    for s in strats:
        for em in exits:
            p = A.A2 / "preds" / f"{s}__{em}.parquet"
            if not p.exists():
                continue
            df = pd.read_parquet(p)
            df = df[df["direction"] == 1].copy()
            if smoke:
                df = df[df["symbol"].isin(ctx["symbol"].unique())].copy()
            df = df.merge(ctx, on=["symbol", "entry_time_ms"], how="inner")
            if len(df) == 0:
                continue
            for model, thr in ml_specs:
                if model == "none_rules_only":
                    d_m = df
                elif model.endswith("_reg"):
                    d_m = df[df[model].values > thr]
                else:
                    d_m = df[df[model].values >= thr]
                if len(d_m) < 10:
                    continue
                for g in gates:
                    dg = apply_gate(d_m, g)
                    if len(dg) < 10:
                        continue
                    ms = A.period_eval(dg, sel_a, sel_b, dll=A.DLL_PCT)
                    mc = A.period_eval(dg, chk_a, chk_b, dll=A.DLL_PCT)
                    cid = f"ex12|{s}|{em}|{model}_{thr}|{g}"
                    records.append({
                        "id": cid,
                        "universe": "futures",
                        "family": "existing12",
                        "strategy": s,
                        "exit": em,
                        "model": model,
                        "thr": thr,
                        "gate": g,
                        "sel_score": round(A.val_score(ms), 4),
                        "selection": ms,
                        "check": mc,
                    })
    out_p = A.A4 / "stage2" / "futures_existing12_summary.json"
    out_p.write_text(json.dumps(records, indent=1))
    A.log(f"[Stage 2] Futures existing 12 evaluated: {len(records)} variants -> {out_p}")
    return records


def _extract_spot_existing_one(args):
    sid, smoke = args
    feat = pd.read_parquet(A.SP_DIR / "spot_features_1h.parquet")
    if smoke:
        syms = sorted(feat["symbol"].unique())[:3]
        feat = feat[feat["symbol"].isin(syms)].copy()
    z = np.load(A.SP_DIR / "spot_1m_arrays.npz")
    ft = np.zeros(0, dtype=np.int64)
    fr = np.zeros(0, dtype=float)
    rows = []
    for sym in sorted(feat["symbol"].unique()):
        m = feat[feat["symbol"] == sym].sort_values("close_time").reset_index(drop=True)
        ct1 = z[f"{sym}|ct"]
        c1 = z[f"{sym}|c"]
        h1 = z[f"{sym}|h"]
        l1 = z[f"{sym}|l"]
        idx_map = {int(t): i for i, t in enumerate(ct1)}
        sd = A.ft20.generate_signal_dir(m, sid)
        idxs = np.nonzero(sd == 1)[0]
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
            res = A.ft20.eval_1m_all_modes(c1, h1, l1, ct1, ft, fr, idx1, 1, sl_pct, tp_pct)
            if res is None:
                continue
            last_i = i
            (ex_a, gr_a, _, _, ex_b, gr_b, _, _, ex_c, gr_c, _, _) = res
            r = m.iloc[i]
            rows.append({
                "symbol": sym, "entry_time_ms": ct, "entry_px": float(c1[idx1]), "direction": 1,
                "exit_time_ms": ex_b, "gross": gr_b, "net": gr_b - A.SPOT_COST_RT,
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
                "btc_regime_aligned": float(r.btc_regime), "strategy": sid, "exit": "be_trail",
            })
    if not rows:
        return sid, 0
    df = pd.DataFrame(rows).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    # Purged walk-forward CatBoost (thread_count=1)
    from catboost import CatBoostClassifier
    tin = df["entry_time_ms"].values
    tex = df["exit_time_ms"].values
    X = df[A.BASE_FEATURE_COLS].to_numpy(dtype=np.float64)
    X = np.where(np.isfinite(X), X, np.nan)
    y = (df["net"].values > 0.0).astype(np.int32)
    cb = np.full(len(df), np.nan)
    for s, e in A.BLOCKS:
        te = np.flatnonzero((tin >= s) & (tin < e))
        tr = tex < s
        if len(te) == 0:
            continue
        if int(tr.sum()) < 50 or y[tr].min() == y[tr].max():
            cb[te] = 0.5
            continue
        clf = CatBoostClassifier(iterations=250, learning_rate=0.04, depth=4, l2_leaf_reg=8.0,
                                 random_seed=42, thread_count=1, verbose=0)
        clf.fit(X[tr], y[tr])
        cb[te] = np.round(clf.predict_proba(X[te])[:, 1], 5)
    df["catboost"] = cb
    keep = ["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net", "gross", "catboost", "strategy", "exit"]
    df[keep].to_parquet(A.A4 / "stage2" / f"spot_existing_{sid}__be_trail.parquet", index=False)
    return sid, len(df)


def eval_spot_existing(smoke: bool = False):
    spot_syms = A.load_spot_1m_into_G()
    strats = SPOT_EXISTING_STRATS[:2] if smoke else SPOT_EXISTING_STRATS
    # Reuse already-extracted spot s03 from arena3 if not smoke
    to_run = []
    for s in strats:
        if s == "s03_ema_trend_pullback" and not smoke and (A.SP_DIR / "spot_preds_s03_ema_trend_pullback__be_trail.parquet").exists():
            continue
        to_run.append((s, smoke))
    if to_run:
        with concurrent.futures.ProcessPoolExecutor(max_workers=min(4, len(to_run))) as ex:
            for sid, n in ex.map(_extract_spot_existing_one, to_run):
                A.log(f"[Stage 2] Spot existing {sid}: {n} rows")

    ctx = pd.read_parquet(A.A4 / "data" / "context_spot_1h.parquet")
    ctx_cols = ["symbol", "close_time", "btc_dema50_up", "btc_adx25", "coin_htf_up", "vol_confirm"]
    ctx = ctx[ctx_cols].rename(columns={"close_time": "entry_time_ms"})

    gates = ["nogate", "btc_dema50_up", "coin_htf_up"] if smoke else SPOT_GATES
    ml_specs = [("none_rules_only", None), ("catboost", 0.55), ("catboost", 0.60), ("catboost", 0.65)]
    if smoke:
        ml_specs = [("none_rules_only", None), ("catboost", 0.60)]

    records = []
    sel_a, sel_b = A.PERIODS["selection"]
    chk_a, chk_b = A.PERIODS["check"]
    for s in strats:
        p = A.A4 / "stage2" / f"spot_existing_{s}__be_trail.parquet"
        if not p.exists() and s == "s03_ema_trend_pullback":
            p = A.SP_DIR / "spot_preds_s03_ema_trend_pullback__be_trail.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p)
        df = df[df["direction"] == 1].copy()
        df = df.merge(ctx, on=["symbol", "entry_time_ms"], how="inner")
        if len(df) == 0:
            continue
        for model, thr in ml_specs:
            d_m = df if model == "none_rules_only" else df[df[model].values >= thr]
            if len(d_m) < 10:
                continue
            for g in gates:
                dg = apply_gate(d_m, g)
                if len(dg) < 10:
                    continue
                ms = A.period_eval(dg, sel_a, sel_b, dll=A.DLL_PCT, spot_syms=spot_syms)
                mc = A.period_eval(dg, chk_a, chk_b, dll=A.DLL_PCT, spot_syms=spot_syms)
                cid = f"ex12spot|{s}|be_trail|{model}_{thr}|{g}"
                records.append({
                    "id": cid,
                    "universe": "spot",
                    "family": "existing12",
                    "strategy": s,
                    "exit": "be_trail",
                    "model": model,
                    "thr": thr,
                    "gate": g,
                    "sel_score": round(A.val_score(ms), 4),
                    "selection": ms,
                    "check": mc,
                })
    out_p = A.A4 / "stage2" / "spot_existing_summary.json"
    out_p.write_text(json.dumps(records, indent=1))
    A.log(f"[Stage 2] Spot existing evaluated: {len(records)} variants -> {out_p}")
    return records


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    (A.A4 / "stage2").mkdir(parents=True, exist_ok=True)
    eval_futures_existing12(smoke=args.smoke)
    eval_spot_existing(smoke=args.smoke)
    A.log(f"[Stage 2] Finished in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
