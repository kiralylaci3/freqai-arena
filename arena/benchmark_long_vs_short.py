#!/usr/bin/env python3
"""
Strictly Causal Long-Only vs. Long + Short (1x) vs. Short-Only (1x) Benchmark on Ubuntu Server.
Reuses the exact Arena causal indicator builder, ML pipeline, and stepped_tp dynamic exit simulator.
Evaluates #1 s10_supertrend_atr + logistic_ridge and #2 s04_donchian_breakout + xgboost across:
  - P1 (Sep 2025 - Apr 2026, data_period2/)
  - P2 (May 2026 - Dec 2026, data/)
  - Fresh 30d, 14d, 7d (data_fresh/, 500.00 USDC start)
Includes +0.03% extra short borrow/funding fee sensitivity check (0.23% RT on shorts vs 0.20% base).
"""
import json
import os
import pathlib
import platform
import subprocess
import sys
import time
import warnings
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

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

BUDAPEST = ZoneInfo("Europe/Budapest")

PAIRS = [
    ("s10_supertrend_atr", "logistic_ridge", "#1 SuperTrend + Logistic"),
    ("s04_donchian_breakout", "xgboost", "#2 Donchian + XGBoost"),
]

MODES = [
    ("long_only", "Long-Only (Spot)", 1),
    ("long_short", "Long + Short (1x)", 0),
    ("short_only", "Short-Only (1x)", -1),
]

POS_FRAC = 0.12
MAX_OPEN = 5
START_EQUITY = 500.0
WINDOWS_DAYS = [30, 14, 7]
SHORT_EXTRA_FEE_PCT = 0.03  # realistic borrow/funding sensitivity (+0.03% per short trade)


def eval_15m_fixed_and_stepped(c15, h15, l15, ct15, idx15: int, direction: int, sl_pct: float, tp_pct: float):
    """
    Strictly causal 15m bar-by-bar simulation for Mode A (fixed, used for ML label & val threshold)
    and Mode C (stepped_tp dynamic exit). Conservative same-bar SL-first rule.
    """
    n15 = len(c15)
    max_step = min(MAX_HOLD_15M, n15 - 1 - idx15)
    if max_step < 4:
        return None

    entry_px = float(c15[idx15])
    atr_eff = sl_pct / SL_ATR_MULT  # == sl_pct / 1.3; 2.6 * atr_eff == tp_pct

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

    # Mode A: Fixed SL = -1.3x ATR, TP = +2.6x ATR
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

    # Mode C: Stepped Dynamic Target Raise (stepped_tp)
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
        int(ct15[idx15 + exit_c]),
        float(gross_c - FEE_RT_PCT),
    )


def extract_dataset(market_data: PeriodMarketData, strategy_id: str, dir_filter: int = 0) -> pd.DataFrame:
    """
    dir_filter: 0 = Long+Short (all), +1 = Long-Only, -1 = Short-Only.
    Applying dir_filter before cooldown ensures Long-Only never has cooldowns triggered by short signals.
    """
    rows = []
    for sym, blob in market_data.symbols.items():
        m = blob["m"]
        c15, h15, l15, ct15, idx_map = blob["c15"], blob["h15"], blob["l15"], blob["ct15"], blob["idx_map"]
        sig_dir = _generate_signal_dir(m, strategy_id)
        if dir_filter == 1:
            idxs = np.nonzero(sig_dir == 1)[0]
        elif dir_filter == -1:
            idxs = np.nonzero(sig_dir == -1)[0]
        else:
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

            res = eval_15m_fixed_and_stepped(c15, h15, l15, ct15, idx15, d, sl_pct, tp_pct)
            if res is None:
                continue
            label_a, ex_a, net_a, ex_c, net_c = res
            last_i = i

            r = m.iloc[i]
            rows.append({
                "symbol": sym,
                "entry_time_ms": ct,
                "label": label_a,
                "exit_time_a": ex_a,
                "net_ret_a": net_a,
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
        "exit_time_a", "net_ret_a", "exit_time_c", "net_ret_c",
    ] + FEATURE_COLS
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows).sort_values("entry_time_ms").reset_index(drop=True)


def simulate_portfolio(
    df: pd.DataFrame,
    exit_col: str,
    ret_col: str,
    start_equity: float = START_EQUITY,
    short_extra_fee: float = 0.0,
) -> dict:
    """12% equity/pos compounding, max 5 concurrent, max 1/symbol."""
    empty = {
        "trades": 0, "long_trades": 0, "short_trades": 0,
        "wr": 0.0, "cum_net": 0.0, "end_usdc": round(start_equity, 2),
        "pf": 0.0, "max_dd": 0.0, "avg_ret": 0.0,
    }
    if df is None or len(df) == 0:
        return empty

    sdf = df.sort_values("entry_time_ms")
    equity = float(start_equity)
    peak = float(start_equity)
    max_dd = 0.0
    active = []
    taken_rets = []
    taken_dirs = []

    t_in_arr = sdf["entry_time_ms"].values
    sym_arr = sdf["symbol"].values
    ex_arr = sdf[exit_col].values
    ret_arr = sdf[ret_col].values
    dir_arr = sdf["direction"].values

    for k in range(len(sdf)):
        t_in = int(t_in_arr[k])
        sym = sym_arr[k]
        still_open = []
        for ex_t, s_open, r_pct in active:
            if ex_t <= t_in:
                equity *= 1.0 + POS_FRAC * (r_pct / 100.0)
                if equity > peak:
                    peak = equity
                dd = (peak - equity) / peak * 100.0
                if dd > max_dd:
                    max_dd = dd
            else:
                still_open.append((ex_t, s_open, r_pct))
        active = still_open

        if len(active) >= MAX_OPEN:
            continue
        if any(s_open == sym for _, s_open, _ in active):
            continue

        d_val = int(dir_arr[k])
        r_val = float(ret_arr[k]) - (short_extra_fee if d_val == -1 else 0.0)
        active.append((int(ex_arr[k]), sym, r_val))
        taken_rets.append(r_val)
        taken_dirs.append(d_val)

    for ex_t, s_open, r_pct in sorted(active, key=lambda x: x[0]):
        equity *= 1.0 + POS_FRAC * (r_pct / 100.0)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

    n = len(taken_rets)
    if n == 0:
        return empty

    arr = np.array(taken_rets, dtype=float)
    darr = np.array(taken_dirs, dtype=int)
    wins = arr[arr > 0]
    losses = arr[arr < 0]
    wr = float((arr > 0).mean() * 100.0)
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(abs(losses.sum())) if len(losses) else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (10.0 if gross_win > 0 else 0.0)
    cum_net = float((equity / start_equity - 1.0) * 100.0)
    return {
        "trades": int(n),
        "long_trades": int((darr == 1).sum()),
        "short_trades": int((darr == -1).sum()),
        "wr": round(wr, 2),
        "cum_net": round(cum_net, 2),
        "end_usdc": round(equity, 2),
        "pf": round(min(pf, 10.0), 4),
        "max_dd": round(max_dd, 2),
        "avg_ret": round(float(arr.mean()), 4),
    }


def fit_and_eval(tr: pd.DataFrame, va: pd.DataFrame, te: pd.DataFrame, model_id: str, n_jobs: int = 1) -> dict:
    """Strictly causal fit on tr, Val threshold selection on va (Mode A), OOS stepped_tp eval on te."""
    if len(tr) < 30 or len(va) < 10 or len(np.unique(tr["label"].astype(int).values)) < 2:
        empty = simulate_portfolio(None, "exit_time_c", "net_ret_c")
        return {
            "train_signals": int(len(tr)),
            "val_signals": int(len(va)),
            "oos_signals": int(len(te)),
            "oos_filtered": 0,
            "auc": 0.5,
            "val_threshold": 0.5,
            "stepped_tp": empty,
            "stepped_tp_short_fee_023": empty,
        }

    X_tr = tr[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_tr = tr["label"].astype(int).values
    X_va = va[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    X_te = te[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_te = te["label"].astype(int).values

    clf = make_model(model_id, n_jobs=n_jobs)
    clf.fit(X_tr, y_tr)

    p_va = clf.predict_proba(X_va)[:, 1]
    p_te = clf.predict_proba(X_te)[:, 1] if len(te) > 0 else np.array([])
    auc_te = float(roc_auc_score(y_te, p_te)) if len(np.unique(y_te)) >= 2 else 0.5

    min_val_trades = max(10, min(20, int(len(va) * 0.12))) if len(va) < 167 else max(20, int(len(va) * 0.12))
    best_thr = float(np.quantile(p_va, 0.30))
    best_val_score = -1e9
    for q in np.linspace(0.15, 0.80, 14):
        thr = float(np.quantile(p_va, q))
        sub_va = va[p_va >= thr]
        if len(sub_va) < min_val_trades:
            continue
        s = simulate_portfolio(sub_va, "exit_time_a", "net_ret_a")
        if s["trades"] < min_val_trades:
            continue
        val_score = s["pf"] * 10.0 + s["cum_net"] - 0.3 * s["max_dd"]
        if val_score > best_val_score:
            best_val_score = val_score
            best_thr = thr

    sub_te = te[p_te >= best_thr] if len(te) > 0 else te
    sim_base = simulate_portfolio(sub_te, "exit_time_c", "net_ret_c", start_equity=START_EQUITY, short_extra_fee=0.0)
    sim_sens = simulate_portfolio(sub_te, "exit_time_c", "net_ret_c", start_equity=START_EQUITY, short_extra_fee=SHORT_EXTRA_FEE_PCT)

    return {
        "train_signals": int(len(tr)),
        "val_signals": int(len(va)),
        "oos_signals": int(len(te)),
        "oos_filtered": int(len(sub_te)),
        "auc": round(auc_te, 4),
        "val_threshold": round(best_thr, 4),
        "stepped_tp": sim_base,
        "stepped_tp_short_fee_023": sim_sens,
    }


def eval_period_split(df: pd.DataFrame, model_id: str, t_tr_end: int, t_va_end: int, n_jobs: int = 1) -> dict:
    """Uses identical calendar cutoffs across Long-Only, Long+Short, and Short-Only."""
    df = df.sort_values("entry_time_ms").reset_index(drop=True)
    tr = df[df["entry_time_ms"] <= t_tr_end]
    va = df[(df["entry_time_ms"] > t_tr_end) & (df["entry_time_ms"] <= t_va_end)]
    te = df[df["entry_time_ms"] > t_va_end]
    res = fit_and_eval(tr, va, te, model_id, n_jobs=n_jobs)
    res["oos_start_budapest"] = datetime.fromtimestamp(t_va_end / 1000.0, tz=BUDAPEST).strftime("%Y-%m-%d %H:%M %Z")
    return res


def eval_fresh_window(df: pd.DataFrame, model_id: str, window_days: int, end_ms: int, n_jobs: int = 1) -> dict:
    start_ms = end_ms - window_days * 86_400_000
    pre = df[df["exit_time_a"] <= start_ms].sort_values("entry_time_ms").reset_index(drop=True)
    te = df[df["entry_time_ms"] >= start_ms].sort_values("entry_time_ms").reset_index(drop=True)
    i_tr = int(len(pre) * 0.75)
    tr, va = pre.iloc[:i_tr], pre.iloc[i_tr:]
    res = fit_and_eval(tr, va, te, model_id, n_jobs=n_jobs)
    res["window_days"] = window_days
    res["window_start_budapest"] = datetime.fromtimestamp(start_ms / 1000.0, tz=BUDAPEST).strftime("%Y-%m-%d %H:%M %Z")
    res["window_end_budapest"] = datetime.fromtimestamp(end_ms / 1000.0, tz=BUDAPEST).strftime("%Y-%m-%d %H:%M %Z")
    return res


def get_services_status():
    svc_status = {}
    for svc in ["freqtrade-arena", "freqai-arena-coordinator", "bnb-fee-keeper.timer"]:
        r = subprocess.run(["systemctl", "--user", "is-active", svc], capture_output=True, text=True)
        svc_status[svc] = r.stdout.strip() or r.stderr.strip()
    return svc_status


def main():
    t0 = time.perf_counter()
    svc_before = get_services_status()
    print(f"[lvs] Host: {platform.node()} | Services before: {svc_before}", flush=True)

    t_load0 = time.perf_counter()
    md_p1 = PeriodMarketData(str(HERE / "data_period2"), "P1 (Sep25-Apr26)")
    md_p2 = PeriodMarketData(str(HERE / "data"), "P2 (May26-Dec26)")
    md_fr = PeriodMarketData(str(HERE / "data_fresh"), "Fresh (May26-Dec21 2026)")
    load_s = round(time.perf_counter() - t_load0, 2)

    # Exact latest closed bar timestamp from data_fresh
    fresh_end_ms = max(int(blob["ct15"][-1]) for blob in md_fr.symbols.values())
    fresh_end_bp = datetime.fromtimestamp(fresh_end_ms / 1000.0, tz=BUDAPEST).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[lvs] Loaded P1 ({len(md_p1.symbols)}), P2 ({len(md_p2.symbols)}), Fresh ({len(md_fr.symbols)}) in {load_s:.2f}s | Fresh end: {fresh_end_bp}", flush=True)

    results = []
    for sid, mid, label in PAIRS:
        print(f"\n==================== {label} ({sid} + {mid}) ====================", flush=True)
        pair_out = {
            "label": label,
            "strategy_id": sid,
            "model_id": mid,
            "modes": {},
        }

        # Extract full Long+Short first to establish identical calendar cutoffs for P1 and P2
        df_p1_all = extract_dataset(md_p1, sid, dir_filter=0)
        df_p2_all = extract_dataset(md_p2, sid, dir_filter=0)
        df_fr_all = extract_dataset(md_fr, sid, dir_filter=0)

        p1_t_tr = int(df_p1_all["entry_time_ms"].iloc[int(len(df_p1_all) * 0.60) - 1])
        p1_t_va = int(df_p1_all["entry_time_ms"].iloc[int(len(df_p1_all) * 0.80) - 1])
        p2_t_tr = int(df_p2_all["entry_time_ms"].iloc[int(len(df_p2_all) * 0.60) - 1])
        p2_t_va = int(df_p2_all["entry_time_ms"].iloc[int(len(df_p2_all) * 0.80) - 1])

        for mkey, mlabel, dfilt in MODES:
            if dfilt == 0:
                df_p1, df_p2, df_fr = df_p1_all, df_p2_all, df_fr_all
            else:
                df_p1 = extract_dataset(md_p1, sid, dir_filter=dfilt)
                df_p2 = extract_dataset(md_p2, sid, dir_filter=dfilt)
                df_fr = extract_dataset(md_fr, sid, dir_filter=dfilt)

            r_p1 = eval_period_split(df_p1, mid, p1_t_tr, p1_t_va, n_jobs=1)
            r_p2 = eval_period_split(df_p2, mid, p2_t_tr, p2_t_va, n_jobs=1)

            comp_base = round(((1.0 + r_p1["stepped_tp"]["cum_net"] / 100.0) * (1.0 + r_p2["stepped_tp"]["cum_net"] / 100.0) - 1.0) * 100.0, 2)
            comp_sens = round(((1.0 + r_p1["stepped_tp_short_fee_023"]["cum_net"] / 100.0) * (1.0 + r_p2["stepped_tp_short_fee_023"]["cum_net"] / 100.0) - 1.0) * 100.0, 2)

            fresh_res = {}
            for wd in WINDOWS_DAYS:
                fresh_res[f"{wd}d"] = eval_fresh_window(df_fr, mid, wd, fresh_end_ms, n_jobs=1)

            pair_out["modes"][mkey] = {
                "label": mlabel,
                "p1": r_p1,
                "p2": r_p2,
                "compounded_16m_net_pct": comp_base,
                "compounded_16m_net_pct_short_fee_023": comp_sens,
                "fresh": fresh_res,
            }

            print(f"\n  --- {mlabel} ---", flush=True)
            for tag, rr in [("P1", r_p1), ("P2", r_p2)]:
                s = rr["stepped_tp"]
                ss = rr["stepped_tp_short_fee_023"]
                print(
                    f"    {tag:4s} | Net={s['cum_net']:+6.2f}% (0.23%sh:{ss['cum_net']:+6.2f}%) | PF={s['pf']:.3f} | WR={s['wr']:5.2f}% | DD={s['max_dd']:5.2f}% | Tr={s['trades']:3d} (L:{s['long_trades']}/S:{s['short_trades']}) | AUC={rr['auc']:.4f}",
                    flush=True,
                )
            print(f"    16m  | Compounded={comp_base:+6.2f}% (0.23%sh:{comp_sens:+6.2f}%)", flush=True)
            for wd in WINDOWS_DAYS:
                rr = fresh_res[f"{wd}d"]
                s = rr["stepped_tp"]
                ss = rr["stepped_tp_short_fee_023"]
                print(
                    f"    {wd:2d}d  | {s['end_usdc']:6.2f} USDC ({s['cum_net']:+6.2f}%, 0.23%sh:{ss['cum_net']:+6.2f}%) | PF={s['pf']:.3f} | WR={s['wr']:5.2f}% | DD={s['max_dd']:5.2f}% | Tr={s['trades']:3d} (L:{s['long_trades']}/S:{s['short_trades']}) | AUC={rr['auc']:.4f}",
                    flush=True,
                )

        results.append(pair_out)

    elapsed_s = round(time.perf_counter() - t0, 2)
    svc_after = get_services_status()
    payload = {
        "generated_at_budapest": datetime.now(tz=BUDAPEST).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "earlier_arena_benchmarks_direction": "Long + Short (1x) — both benchmark_dynamic_exits.py and benchmark_fresh_30_14_7.py evaluated sig_dir in (+1, -1)",
        "fresh_end_ms": fresh_end_ms,
        "fresh_end_budapest": fresh_end_bp,
        "spec": {
            "exit_mode": "stepped_tp (Mode C: initial SL -1.3x ATR / TP +2.6x ATR; +2.0x -> SL +1.0x / TP +4.0x; +3.5x -> SL +2.5x / TP +6.0x)",
            "fee_rt_pct_base": FEE_RT_PCT,
            "short_extra_fee_sensitivity_pct": SHORT_EXTRA_FEE_PCT,
            "pos_frac": POS_FRAC,
            "max_open": MAX_OPEN,
            "max_per_symbol": 1,
            "max_hold_15m": MAX_HOLD_15M,
            "start_equity_usdc_fresh": START_EQUITY,
            "n_jobs": 1,
            "nice": 10,
        },
        "services_before": svc_before,
        "services_after": svc_after,
        "elapsed_s": elapsed_s,
        "results": results,
    }
    out_path = HERE / "results_long_vs_short.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\n[lvs] DONE in {elapsed_s:.2f}s | Services after: {svc_after} | Saved -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
