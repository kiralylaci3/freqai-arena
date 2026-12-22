#!/usr/bin/env python3
"""
Strictly Causal Dynamic Exit Benchmark on Ubuntu Server.
Compares Mode A (Fixed TP/SL), Mode B (Breakeven + Trailing), Mode C (Stepped Dynamic Target Raise)
on the Top 3 Arena Dual-OOS winners across Period 1 (Sep 2025 - Apr 2026) and Period 2 (May - Dec 2026).

Portfolio sim spec: 12% equity/position compounding, max 5 concurrent, max 1/symbol, 0.2% round-trip fee,
72h max horizon on 15m bars, conservative same-bar SL-first, zero lookahead.
"""
import json
import os
import pathlib
import platform
import subprocess
import sys
import time
import warnings

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from arena_strategies import (
    FEE_RT_PCT,
    FEATURE_COLS,
    MAX_HOLD_15M,
    SL_ATR_MULT,
    SL_MAX_PCT,
    SL_MIN_PCT,
    TP_ATR_MULT,
    PeriodMarketData,
    _generate_signal_dir,
)
from arena_models import make_model

warnings.filterwarnings("ignore")

TOP3 = [
    ("s10_supertrend_atr", "logistic_ridge", "#1 SuperTrend + Logistic"),
    ("s04_donchian_breakout", "xgboost", "#2 Donchian + XGBoost"),
    ("s06_rsi_mean_reversion", "catboost", "#3 RSI MeanRev + CatBoost"),
]

POS_FRAC = 0.12
MAX_OPEN = 5


def eval_15m_all_modes(c15, h15, l15, ct15, idx15: int, direction: int, sl_pct: float, tp_pct: float):
    """
    Strictly causal 15m bar-by-bar simulation for Modes A, B, and C.
    Conservative same-bar rule: ALWAYS check current SL first before TP or updating trailing/step levels.
    Uses atr_eff = sl_pct / 1.3 so all ATR multiples stay strictly consistent with clamped [1.0%, 3.5%] SL.
    """
    n15 = len(c15)
    max_step = min(MAX_HOLD_15M, n15 - 1 - idx15)
    if max_step < 4:
        return None

    entry_px = float(c15[idx15])
    atr_eff = sl_pct / SL_ATR_MULT  # == sl_pct / 1.3; 2.6 * atr_eff == tp_pct

    # Precompute signed favorable/adverse excursion % arrays for steps 1..max_step
    sl_slice_h = h15[idx15 + 1 : idx15 + max_step + 1]
    sl_slice_l = l15[idx15 + 1 : idx15 + max_step + 1]
    end_close = float(c15[idx15 + max_step])

    if direction == 1:
        fav_arr = (sl_slice_h / entry_px - 1.0) * 100.0
        adv_arr = (sl_slice_l / entry_px - 1.0) * 100.0
        end_ret = (end_close / entry_px - 1.0) * 100.0
    else:
        fav_arr = (1.0 - sl_slice_l / entry_px) * 100.0
        adv_arr = (1.0 - sl_slice_h / entry_px) * 100.0
        end_ret = (1.0 - end_close / entry_px) * 100.0

    # --- Mode A: Fixed SL = -1.3x ATR, TP = +2.6x ATR ---
    label_a = 0
    exit_a = max_step
    gross_a = end_ret
    neg_sl = -sl_pct
    for step in range(max_step):
        if adv_arr[step] <= neg_sl:
            label_a = 0
            exit_a = step + 1
            gross_a = neg_sl
            break
        if fav_arr[step] >= tp_pct:
            label_a = 1
            exit_a = step + 1
            gross_a = tp_pct
            break

    # --- Mode B: Breakeven + Trailing Target (no hard TP cap, 72h max horizon) ---
    # Initial SL = -1.3x ATR.
    # Once peak_fav >= +1.5x ATR -> SL = max(SL, +0.25% gross buffer).
    # Once peak_fav >= +2.6x ATR -> SL = max(SL, +1.8x ATR, peak_fav - 1.2x ATR).
    # Strictly causal: check SL hit on bar BEFORE updating peak_fav / SL from that bar.
    sl_b = -sl_pct
    peak_fav = 0.0
    be_trig = 1.5 * atr_eff
    tr_trig = 2.6 * atr_eff
    tr_lock = 1.8 * atr_eff
    tr_dist = 1.2 * atr_eff
    exit_b = max_step
    gross_b = end_ret
    for step in range(max_step):
        if adv_arr[step] <= sl_b:
            exit_b = step + 1
            gross_b = sl_b
            break
        fh = float(fav_arr[step])
        if fh > peak_fav:
            peak_fav = fh
        if peak_fav >= be_trig:
            if 0.25 > sl_b:
                sl_b = 0.25
        if peak_fav >= tr_trig:
            cand = max(tr_lock, peak_fav - tr_dist)
            if cand > sl_b:
                sl_b = cand

    # --- Mode C: Stepped Dynamic Target Raise ---
    # Initial SL = -1.3x ATR, TP = +2.6x ATR.
    # Strictly causal bar-by-bar: check current SL/TP first, then step up if threshold reached!
    # Threshold 1 (+2.0x ATR): SL -> +1.0x ATR, TP -> +4.0x ATR
    # Threshold 2 (+3.5x ATR): SL -> +2.5x ATR, TP -> +6.0x ATR
    sl_c = -sl_pct
    tp_c = tp_pct
    stage = 0
    s1_trig = 2.0 * atr_eff
    s1_sl = 1.0 * atr_eff
    s1_tp = 4.0 * atr_eff
    s2_trig = 3.5 * atr_eff
    s2_sl = 2.5 * atr_eff
    s2_tp = 6.0 * atr_eff
    exit_c = max_step
    gross_c = end_ret
    for step in range(max_step):
        if adv_arr[step] <= sl_c:
            exit_c = step + 1
            gross_c = sl_c
            break
        fh = float(fav_arr[step])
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

    return (
        label_a,
        int(ct15[idx15 + exit_a]),
        float(gross_a - FEE_RT_PCT),
        int(ct15[idx15 + exit_b]),
        float(gross_b - FEE_RT_PCT),
        int(ct15[idx15 + exit_c]),
        float(gross_c - FEE_RT_PCT),
    )


def extract_dataset_3modes(market_data: PeriodMarketData, strategy_id: str) -> pd.DataFrame:
    rows = []
    for sym, blob in market_data.symbols.items():
        m = blob["m"]
        c15, h15, l15, ct15, idx_map = blob["c15"], blob["h15"], blob["l15"], blob["ct15"], blob["idx_map"]
        sig_dir = _generate_signal_dir(m, strategy_id)
        idxs = np.nonzero(sig_dir)[0]
        if len(idxs) == 0:
            continue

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
            sl_pct = float(np.clip(SL_ATR_MULT * atr_val, SL_MIN_PCT, SL_MAX_PCT))
            tp_pct = float(np.clip(TP_ATR_MULT * atr_val, 2.0 * SL_MIN_PCT, 2.0 * SL_MAX_PCT))

            res = eval_15m_all_modes(c15, h15, l15, ct15, idx15, d, sl_pct, tp_pct)
            if res is None:
                continue
            label_a, ex_a, net_a, ex_b, net_b, ex_c, net_c = res
            last_i = i

            r = m.iloc[i]
            rows.append({
                "symbol": sym,
                "entry_time_ms": ct,
                "label": label_a,
                "exit_time_a": ex_a,
                "net_ret_a": net_a,
                "exit_time_b": ex_b,
                "net_ret_b": net_b,
                "exit_time_c": ex_c,
                "net_ret_c": net_c,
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

    cols = [
        "symbol", "entry_time_ms", "label",
        "exit_time_a", "net_ret_a", "exit_time_b", "net_ret_b", "exit_time_c", "net_ret_c",
    ] + FEATURE_COLS
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows).sort_values("entry_time_ms").reset_index(drop=True)


def simulate_portfolio_spec(df: pd.DataFrame, exit_col: str, ret_col: str, pos_frac: float = POS_FRAC, max_open: int = MAX_OPEN) -> dict:
    """12% equity/pos compounding, max 5 concurrent, max 1/symbol."""
    if df is None or len(df) == 0:
        return {"trades": 0, "wr": 0.0, "cum_net": 0.0, "pf": 0.0, "max_dd": 0.0, "avg_ret": 0.0}

    sdf = df.sort_values("entry_time_ms")
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    active = []  # (exit_time_ms, symbol, ret_pct)
    taken_rets = []

    t_in_arr = sdf["entry_time_ms"].values
    sym_arr = sdf["symbol"].values
    ex_arr = sdf[exit_col].values
    ret_arr = sdf[ret_col].values

    for k in range(len(sdf)):
        t_in = int(t_in_arr[k])
        sym = sym_arr[k]
        still_open = []
        for ex_t, s_open, r_pct in active:
            if ex_t <= t_in:
                equity *= 1.0 + pos_frac * (r_pct / 100.0)
                if equity > peak:
                    peak = equity
                dd = (peak - equity) / peak * 100.0
                if dd > max_dd:
                    max_dd = dd
            else:
                still_open.append((ex_t, s_open, r_pct))
        active = still_open

        if len(active) >= max_open:
            continue
        if any(s_open == sym for _, s_open, _ in active):
            continue

        r_val = float(ret_arr[k])
        active.append((int(ex_arr[k]), sym, r_val))
        taken_rets.append(r_val)

    for ex_t, s_open, r_pct in sorted(active, key=lambda x: x[0]):
        equity *= 1.0 + pos_frac * (r_pct / 100.0)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

    n = len(taken_rets)
    if n == 0:
        return {"trades": 0, "wr": 0.0, "cum_net": 0.0, "pf": 0.0, "max_dd": 0.0, "avg_ret": 0.0}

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
        "avg_ret": round(float(arr.mean()), 4),
    }


def evaluate_period_3modes(df: pd.DataFrame, model_id: str, n_jobs: int = 1) -> dict:
    """
    Chronological 60% Train / 20% Val / 20% untouched OOS Test.
    Trains the exact Arena model on Mode A's label and picks threshold on Val using Mode A
    (strictly causal, zero peeking at test), then evaluates the exact same OOS entries
    under Modes A, B, and C.
    """
    df = df.sort_values("entry_time_ms").reset_index(drop=True)
    n = len(df)
    i_tr = int(n * 0.60)
    i_va = int(n * 0.80)
    tr, va, te = df.iloc[:i_tr], df.iloc[i_tr:i_va], df.iloc[i_va:]

    X_tr = tr[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_tr = tr["label"].astype(int).values
    X_va = va[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    X_te = te[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_te = te["label"].astype(int).values

    clf = make_model(model_id, n_jobs=n_jobs)
    t_fit0 = time.perf_counter()
    clf.fit(X_tr, y_tr)
    fit_s = time.perf_counter() - t_fit0

    p_va = clf.predict_proba(X_va)[:, 1]
    p_te = clf.predict_proba(X_te)[:, 1]
    auc_te = float(roc_auc_score(y_te, p_te)) if len(np.unique(y_te)) >= 2 else 0.5

    # Val threshold selection on Mode A (exact Arena method)
    min_val_trades = max(20, int(len(va) * 0.12))
    best_thr = float(np.quantile(p_va, 0.30))
    best_val_score = -1e9
    for q in np.linspace(0.15, 0.80, 14):
        thr = float(np.quantile(p_va, q))
        sub_va = va[p_va >= thr]
        if len(sub_va) < min_val_trades:
            continue
        s = simulate_portfolio_spec(sub_va, "exit_time_a", "net_ret_a")
        if s["trades"] < min_val_trades:
            continue
        val_score = s["pf"] * 10.0 + s["cum_net"] - 0.3 * s["max_dd"]
        if val_score > best_val_score:
            best_val_score = val_score
            best_thr = thr

    sub_te = te[p_te >= best_thr]
    modes = {
        "mode_a_fixed": simulate_portfolio_spec(sub_te, "exit_time_a", "net_ret_a"),
        "mode_b_be_trail": simulate_portfolio_spec(sub_te, "exit_time_b", "net_ret_b"),
        "mode_c_stepped": simulate_portfolio_spec(sub_te, "exit_time_c", "net_ret_c"),
    }
    return {
        "total_signals": int(n),
        "oos_signals": int(len(te)),
        "oos_filtered": int(len(sub_te)),
        "auc": round(auc_te, 4),
        "val_threshold": round(best_thr, 4),
        "fit_s": round(fit_s, 3),
        "modes": modes,
    }


def get_system_info():
    cpu_model = "unknown"
    try:
        out = subprocess.check_output(["lscpu"], text=True)
        for line in out.splitlines():
            if "Model name:" in line:
                cpu_model = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass
    uptime_str = subprocess.check_output(["uptime"], text=True).strip()
    svc_status = {}
    for svc in ["freqtrade", "freqtrade-futures", "freqtrade-arena", "freqai-arena-coordinator"]:
        r = subprocess.run(["systemctl", "--user", "is-active", svc], capture_output=True, text=True)
        svc_status[svc] = r.stdout.strip() or r.stderr.strip()
    return {
        "hostname": platform.node(),
        "cpu_model": cpu_model,
        "cpu_cores": os.cpu_count(),
        "uptime": uptime_str,
        "services": svc_status,
    }


def main():
    n_jobs = 1  # Matches arena_worker.py default on 2-core server, leaves 1 core free for live paper bots
    t_total0 = time.perf_counter()
    sys_before = get_system_info()
    print(f"[bench] Host: {sys_before['hostname']} | CPU: {sys_before['cpu_model']} ({sys_before['cpu_cores']} cores) | n_jobs={n_jobs}", flush=True)
    print(f"[bench] Before: {sys_before['uptime']}", flush=True)

    p1_dir = str(HERE / "data_period2")
    p2_dir = str(HERE / "data")

    t_data0 = time.perf_counter()
    md_p1 = PeriodMarketData(p1_dir, "P1 (Sep25-Apr26)")
    md_p2 = PeriodMarketData(p2_dir, "P2 (May26-Dec26)")
    data_load_s = round(time.perf_counter() - t_data0, 2)
    print(f"[bench] Data loading + feature build total: {data_load_s:.2f}s", flush=True)

    results = []
    for sid, mid, label in TOP3:
        t_pair0 = time.perf_counter()
        t_ex0 = time.perf_counter()
        df1 = extract_dataset_3modes(md_p1, sid)
        df2 = extract_dataset_3modes(md_p2, sid)
        extract_s = round(time.perf_counter() - t_ex0, 2)

        t_ml0 = time.perf_counter()
        r1 = evaluate_period_3modes(df1, mid, n_jobs=n_jobs)
        r2 = evaluate_period_3modes(df2, mid, n_jobs=n_jobs)
        ml_s = round(time.perf_counter() - t_ml0, 2)

        pair_s = round(time.perf_counter() - t_pair0, 2)
        results.append({
            "label": label,
            "strategy_id": sid,
            "model_id": mid,
            "timing_s": {
                "extract_p1_p2_s": extract_s,
                "ml_and_sim_p1_p2_s": ml_s,
                "pair_total_s": pair_s,
            },
            "p1": r1,
            "p2": r2,
        })
        print(f"\n=== {label} ({sid} + {mid}) | total={pair_s:.2f}s (extract={extract_s:.2f}s, ml+sim={ml_s:.2f}s) ===", flush=True)
        for ptag, pr in [("P1", r1), ("P2", r2)]:
            print(f"  {ptag} (AUC={pr['auc']:.4f}, thr={pr['val_threshold']:.4f}, fit={pr['fit_s']:.2f}s):", flush=True)
            for mkey, mlabel in [("mode_a_fixed", "Mode A Fixed   "), ("mode_b_be_trail", "Mode B BE+Trail"), ("mode_c_stepped", "Mode C Stepped ")]:
                m = pr["modes"][mkey]
                print(
                    f"    {mlabel}: CumNet={m['cum_net']:+6.2f}% | PF={m['pf']:.3f} | WR={m['wr']:5.2f}% | MaxDD={m['max_dd']:5.2f}% | Trades={m['trades']:3d}",
                    flush=True,
                )

    total_compute_s = round(time.perf_counter() - t_total0, 2)
    sys_after = get_system_info()

    # Realistic 84-job Arena tournament extrapolation on server alone:
    # In arena_worker.py: data loads ONCE (data_load_s), each of 12 strategies extracts ONCE (avg extract_s * 12),
    # and 84 jobs run ML fit+sim (12 are none_rules_only ~0.2s, 72 are ML models across 6 families).
    # Average ML+sim across our 3 diverse models (fast logistic, medium xgboost, heavier catboost) gives realistic per-ML-job time.
    avg_extract_s = sum(r["timing_s"]["extract_p1_p2_s"] for r in results) / len(results)
    avg_ml_s = sum(r["timing_s"]["ml_and_sim_p1_p2_s"] for r in results) / len(results)
    # Slightly conservative 1.25x factor for ExtraTrees/MLP/LightGBM variance
    est_84_s_optimistic = data_load_s + 12 * avg_extract_s + 72 * avg_ml_s + 12 * 0.3
    est_84_s_conservative = data_load_s + 12 * avg_extract_s + 72 * (avg_ml_s * 1.35) + 12 * 0.5

    out_payload = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "spec": {
            "fee_rt_pct": FEE_RT_PCT,
            "max_hold_15m": MAX_HOLD_15M,
            "pos_frac": POS_FRAC,
            "max_open": MAX_OPEN,
            "max_per_symbol": 1,
            "n_jobs": n_jobs,
            "nice": 10,
        },
        "system_before": sys_before,
        "system_after": sys_after,
        "timings_s": {
            "data_load_and_features_s": data_load_s,
            "total_compute_s": total_compute_s,
            "avg_strategy_extract_p1_p2_s": round(avg_extract_s, 2),
            "avg_ml_sim_p1_p2_s": round(avg_ml_s, 2),
            "est_full_84_jobs_s_base": round(est_84_s_optimistic, 1),
            "est_full_84_jobs_min_base": round(est_84_s_optimistic / 60.0, 2),
            "est_full_84_jobs_s_conservative": round(est_84_s_conservative, 1),
            "est_full_84_jobs_min_conservative": round(est_84_s_conservative / 60.0, 2),
        },
        "results": results,
    }

    out_path = HERE / "results_dynamic_exits.json"
    out_path.write_text(json.dumps(out_payload, indent=2), encoding="utf-8")
    print(f"\n[bench] TOTAL COMPUTE: {total_compute_s:.2f}s (data={data_load_s:.2f}s)", flush=True)
    print(f"[bench] Estimated full 84-job Arena on server alone: {est_84_s_optimistic/60:.1f} - {est_84_s_conservative/60:.1f} min", flush=True)
    print(f"[bench] After: {sys_after['uptime']}", flush=True)
    print(f"[bench] Services after: {sys_after['services']}", flush=True)
    print(f"[bench] Saved -> {out_path}", flush=True)


if __name__ == "__main__":
    main()

