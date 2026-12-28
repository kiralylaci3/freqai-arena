#!/usr/bin/env python3
"""Stage 4: Strictly purged walk-forward CatBoost (classification + regression) long-only ML models
for all 10 new long strategies + pooled ensemble across all 4 exit modes on Futures (39) and Spot (31).
Training set for each 30d block strictly satisfies exit_time_ms < block_start (zero leakage).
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


def _fit_one(args):
    uname, sname, em, smoke = args
    ext_p = A.A4 / "stage3" / f"new_long_{uname}_extract.parquet"
    df_all = pd.read_parquet(ext_p)
    if sname == "L_ALL_POOLED":
        df = df_all.sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    else:
        df = df_all[df_all["strategy"] == sname].sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    if len(df) < 30:
        return uname, sname, em, len(df), "too_few"

    ex_col = f"exit_time_{em}"
    net_col = f"net_{em}"
    tin = df["entry_time_ms"].values.astype(np.int64)
    tex = df[ex_col].values.astype(np.int64)
    X = df[A.ALL_LONG_FEATURES].to_numpy(dtype=np.float64)
    X = np.where(np.isfinite(X), X, np.nan)
    y_cls = (df[net_col].values > 0.0).astype(np.int32)
    y_reg = df[net_col].values.astype(float)

    from catboost import CatBoostClassifier, CatBoostRegressor
    n_iter = 60 if smoke else 250

    cb_p = np.full(len(df), np.nan, dtype=float)
    cb_r = np.full(len(df), np.nan, dtype=float)

    for s, e in A.BLOCKS:
        te = np.flatnonzero((tin >= s) & (tin < e))
        if len(te) == 0:
            continue
        tr = tex < s
        ntr = int(tr.sum())
        if ntr < 50 or y_cls[tr].min() == y_cls[tr].max():
            cb_p[te] = 0.5
            cb_r[te] = 0.0
            continue
        clf = CatBoostClassifier(
            iterations=n_iter, learning_rate=0.04, depth=4, l2_leaf_reg=8.0,
            random_seed=42, thread_count=1, verbose=0,
        )
        clf.fit(X[tr], y_cls[tr])
        cb_p[te] = np.round(clf.predict_proba(X[te])[:, 1], 5)

        reg = CatBoostRegressor(
            iterations=n_iter, learning_rate=0.03, depth=4, l2_leaf_reg=8.0,
            loss_function="RMSE", random_seed=42, thread_count=1, verbose=0,
        )
        reg.fit(X[tr], y_reg[tr])
        cb_r[te] = np.round(reg.predict(X[te]), 5)

    out = pd.DataFrame({
        "symbol": df["symbol"].values,
        "entry_time_ms": tin,
        "entry_px": df["entry_px"].values.astype(float),
        "direction": np.ones(len(df), dtype=np.int8),
        "exit_time_ms": tex,
        "net": y_reg,
        "catboost": cb_p,
        "catboost_reg": cb_r,
        "btc_dema50_up": df["btc_dema50_up"].values.astype(bool),
        "btc_adx25": df["btc_adx25"].values.astype(bool),
        "coin_htf_up": df["coin_htf_up"].values.astype(bool),
        "funding_low": df["funding_low"].values.astype(bool),
        "funding_neg": df["funding_neg"].values.astype(bool),
        "vol_confirm": df["vol_confirm"].values.astype(bool),
        "strategy": sname,
        "exit": em,
    })
    out_p = A.A4 / "stage4" / f"preds_{uname}__{sname}__{em}.parquet"
    out.to_parquet(out_p, index=False)
    return uname, sname, em, len(out), "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    t0 = time.time()
    (A.A4 / "stage4").mkdir(parents=True, exist_ok=True)

    jobs = []
    for uname in ("futures", "spot"):
        ext_p = A.A4 / "stage3" / f"new_long_{uname}_extract.parquet"
        if not ext_p.exists():
            continue
        strats = sorted(pd.read_parquet(ext_p, columns=["strategy"])["strategy"].unique())
        if args.smoke:
            strats = strats[:2]
            exits = ["be_trail", "atr_trail"]
        else:
            strats = strats + ["L_ALL_POOLED"]
            exits = A.EXITS_4
        for s in strats:
            for em in exits:
                jobs.append((uname, s, em, args.smoke))

    A.log(f"[Stage 4] Running {len(jobs)} walk-forward ML jobs with {args.workers} workers (smoke={args.smoke})...")
    ok = 0
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.workers) as ex:
        for uname, sname, em, n, st in ex.map(_fit_one, jobs):
            if st == "ok":
                ok += 1
    A.log(f"[Stage 4] Done {ok}/{len(jobs)} jobs in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
