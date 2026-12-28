#!/usr/bin/env python3
"""GB-110 Split Long/Short + Sideways Block Backtest (read-only on live system)."""
import json
import pathlib
import sys
import numpy as np
import pandas as pd

A4 = pathlib.Path.home() / "freqtrade" / "arena4"
sys.path.insert(0, str(A4))
import a4lib as A

spot_syms = A.load_spot_1m_into_G()

# 1. Load context (btc_adx14, coin_adx14, coin_htf_up)
ctx_fut = pd.read_parquet(
    A4 / "data" / "context_futures_1h.parquet",
    columns=["symbol", "close_time", "btc_adx14", "coin_adx14", "coin_htf_up"],
).rename(columns={"close_time": "entry_time_ms"})
ctx_sp = pd.read_parquet(
    A4 / "data" / "context_spot_1h.parquet",
    columns=["symbol", "close_time", "btc_adx14", "coin_adx14", "coin_htf_up"],
).rename(columns={"close_time": "entry_time_ms"})

# 2. Load s03 stepped_tp OOS preds (current live after weekly swap: xgboost, stepped_tp, thr=0.60)
fut_s03 = pd.read_parquet(A.A2 / "preds" / "s03_ema_trend_pullback__stepped_tp.parquet")
fut_s03 = fut_s03.merge(ctx_fut, on=["symbol", "entry_time_ms"], how="left")
fut_s03["prio"] = 0

sp_s03 = pd.read_parquet(A.SP_DIR / "spot_preds_s03_ema_trend_pullback__stepped_tp.parquet")
sp_s03 = sp_s03.merge(ctx_sp, on=["symbol", "entry_time_ms"], how="left")
sp_s03["prio"] = 1

# 3. Load L05_vcp_breakout + be_trail + coin_htf_up (futures & spot)
def load_l05(path, prio):
    df = pd.read_parquet(path)
    df = df[(df["strategy"] == "L05_vcp_breakout") & (df["coin_htf_up"] == True)].copy()
    df["exit_time_ms"] = df["exit_time_be_trail"].astype(np.int64)
    df["net"] = df["net_be_trail"].astype(float)
    df["direction"] = 1
    df["prio"] = prio
    return df[["symbol", "entry_time_ms", "exit_time_ms", "net", "entry_px", "direction", "btc_adx14", "coin_adx14", "prio"]]

l05_fut = load_l05(A4 / "stage3" / "new_long_futures_extract.parquet", prio=0)
l05_sp = load_l05(A4 / "stage3" / "new_long_spot_extract.parquet", prio=1)

COLS = ["symbol", "entry_time_ms", "exit_time_ms", "net", "entry_px", "direction", "btc_adx14", "coin_adx14", "prio"]

SIDEWAYS_GATES = {
    "none": lambda d: np.ones(len(d), dtype=bool),
    "btc_adx>=20": lambda d: d["btc_adx14"].fillna(0.0).values >= 20.0,
    "btc_adx>=25": lambda d: d["btc_adx14"].fillna(0.0).values >= 25.0,
    "coin_adx>=20": lambda d: d["coin_adx14"].fillna(0.0).values >= 20.0,
    "coin_adx>=25": lambda d: d["coin_adx14"].fillna(0.0).values >= 25.0,
    "btc>=20&coin>=20": lambda d: (d["btc_adx14"].fillna(0.0).values >= 20.0) & (d["coin_adx14"].fillna(0.0).values >= 20.0),
    "btc>=20|coin>=25": lambda d: (d["btc_adx14"].fillna(0.0).values >= 20.0) | (d["coin_adx14"].fillna(0.0).values >= 25.0),
}

def eval_all(df):
    sel = A.period_eval(df, *A.PERIODS["selection"], spot_syms=spot_syms)
    chk = A.period_eval(df, *A.PERIODS["check"], spot_syms=spot_syms)
    w16 = A.evaluate_16w(df, spot_syms=spot_syms)
    return dict(sel=sel, chk=chk, w16=w16)

def fmt_row(name, r):
    s, c, w = r["sel"], r["chk"], r["w16"]
    return (
        f"{name:42s} | "
        f"SEL {s['net_pct']:+6.2f}% DD {s['dd']:5.2f}% n={s['trades']:3d} ({s['trades_per_day']:.2f}/d) | "
        f"CHK {c['net_pct']:+6.2f}% DD {c['dd']:5.2f}% n={c['trades']:3d} ({c['trades_per_day']:.2f}/d) | "
        f"16W {w['continuous_net_pct']:+6.2f}% (rst {w['restart_net_pct']:+6.2f}%) DD {w['overall_dd']:5.2f}% pos {w['pos_windows']:2d}/16 n={w['trades_16w']:3d}"
    )

# Baseline (Current Live post-weekly swap: s03 xgb stepped_tp thr=0.60)
base_fut = fut_s03[fut_s03["xgboost"] >= 0.60][COLS].copy()
base_fut_s = base_fut[base_fut["direction"] == -1].copy()
base_fut_l = base_fut[base_fut["direction"] == 1].copy()
base_sp = sp_s03[sp_s03["xgboost"] >= 0.60][COLS].copy()
base_comb = pd.concat([base_fut, base_sp], ignore_index=True)

print("=== 1. BASELINE (Current Live: s03_ema_trend_pullback / xgboost / stepped_tp / thr=0.60) ===")
res_base = {}
for name, df in [
    ("BASE Combined (Fut L+S + Spot L)", base_comb),
    ("BASE Futures (L+S)", base_fut),
    ("BASE Futures SHORT only", base_fut_s),
    ("BASE Futures LONG only", base_fut_l),
    ("BASE Spot LONG only", base_sp),
]:
    r = eval_all(df)
    res_base[name] = r
    print(fmt_row(name, r))

cur = res_base["BASE Combined (Fut L+S + Spot L)"]

print("\n=== 2. LONG SYSTEM ONLY (L05_vcp_breakout + be_trail + coin_htf_up) ===")
for gname, gfn in SIDEWAYS_GATES.items():
    sp_g = l05_sp[gfn(l05_sp)]
    ft_g = l05_fut[gfn(l05_fut)]
    both_g = pd.concat([ft_g, sp_g], ignore_index=True)
    print(fmt_row(f"LONG Spot L05 [{gname}]", eval_all(sp_g)))
    print(fmt_row(f"LONG Fut  L05 [{gname}]", eval_all(ft_g)))
    print(fmt_row(f"LONG Both L05 [{gname}]", eval_all(both_g)))

print("\n=== 3. SHORT SYSTEM ONLY (Fut s03 xgb stepped_tp thr=0.60, direction=-1) ===")
for gname, gfn in SIDEWAYS_GATES.items():
    sh_g = base_fut_s[gfn(base_fut_s)]
    print(fmt_row(f"SHORT Fut s03 0.60 [{gname}]", eval_all(sh_g)))

print("\n=== 4. COMBINED SPLIT SYSTEMS (Deploy Rule vs BASE Combined) ===")
print(f"Deploy rule: SEL >= {cur['sel']['net_pct']:+.2f}%, CHK >= {cur['chk']['net_pct']:+.2f}%, SEL_DD <= {cur['sel']['dd']+2.0:.2f}%, CHK_DD <= {cur['chk']['dd']+2.0:.2f}%")
summary_rows = []
for gname, gfn in SIDEWAYS_GATES.items():
    sh_g = base_fut_s[gfn(base_fut_s)]
    sp_g = l05_sp[gfn(l05_sp)]
    ft_g = l05_fut[gfn(l05_fut)]

    comb_sp_only = pd.concat([sh_g, sp_g], ignore_index=True)
    comb_fut_sp = pd.concat([sh_g, ft_g, sp_g], ignore_index=True)

    for vname, df in [
        (f"SPLIT_A (FutS + SpotL05) [{gname}]", comb_sp_only),
        (f"SPLIT_B (FutS+L05 + SpotL05) [{gname}]", comb_fut_sp),
    ]:
        r = eval_all(df)
        ok = (
            r["sel"]["net_pct"] >= cur["sel"]["net_pct"]
            and r["chk"]["net_pct"] >= cur["chk"]["net_pct"]
            and r["sel"]["dd"] <= cur["sel"]["dd"] + 2.0
            and r["chk"]["dd"] <= cur["chk"]["dd"] + 2.0
        )
        tag = "PASS" if ok else "fail"
        print(f"[{tag}] " + fmt_row(vname, r))
        summary_rows.append(dict(name=vname, gate=gname, pass_rule=ok, res=r))

print("\n=== 5. SHORT THRESHOLD SENSITIVITY (on SPLIT_A with top gates) ===")
for thr in [0.58, 0.60, 0.62, 0.65]:
    sh_t = fut_s03[(fut_s03["xgboost"] >= thr) & (fut_s03["direction"] == -1)][COLS].copy()
    for gname in ["btc_adx>=20", "btc_adx>=25", "coin_adx>=20", "btc>=20|coin>=25"]:
        gfn = SIDEWAYS_GATES[gname]
        df = pd.concat([sh_t[gfn(sh_t)], l05_sp[gfn(l05_sp)]], ignore_index=True)
        r = eval_all(df)
        ok = (
            r["sel"]["net_pct"] >= cur["sel"]["net_pct"]
            and r["chk"]["net_pct"] >= cur["chk"]["net_pct"]
            and r["sel"]["dd"] <= cur["sel"]["dd"] + 2.0
            and r["chk"]["dd"] <= cur["chk"]["dd"] + 2.0
        )
        print(f"[{'PASS' if ok else 'fail'}] " + fmt_row(f"SPLIT_A thr={thr:.2f} [{gname}]", r))

out_p = A4 / "gb110_split_results.json"
out_p.write_text(json.dumps(dict(baseline=res_base, split=summary_rows), indent=2))
print(f"\nSaved {out_p}")
