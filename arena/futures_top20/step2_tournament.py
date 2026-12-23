#!/usr/bin/env python3
"""
Step 2: Full Walk-Forward Arena Tournament for Top-20 USDC Perpetuals.
- 12 strategies x 6 ML model families (+ none_rules_only baseline) x 3 exit modes (fixed, be_trail, stepped_tp)
- Strictly causal monthly walk-forward retraining with exact label purging (exit_time < fold_start)
- Validation-only selection (2025-11-01 .. 2026-08-01), frozen evaluation on Holdout (2026-08-01 .. 2026-12-21 23:00 UTC)
- 97% equity split over max 5 positions (19.4% each), max 1 per symbol, compounding, 500 USDC start for fresh 30/14/7d windows
- Validation-to-Holdout rank stability, 5,000x bootstrap CI, long/short attribution, period breakdown, live-fee sensitivity.
"""
import datetime
import json
import os
import sys
import time
import warnings
import numpy as np
import pandas as pd
from scipy.stats import spearmanr, kendalltau

sys.path.insert(0, os.path.expanduser("~/freqtrade/arena"))
from arena_strategies import FEATURE_COLS
from arena_models import make_model

warnings.filterwarnings("ignore")

BASE_DIR = os.path.expanduser("~/freqtrade/arena/futures_top20")
DS_DIR = os.path.join(BASE_DIR, "datasets")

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

ML_MODELS = [
    ("lightgbm", "LightGBM"),
    ("xgboost", "XGBoost"),
    ("catboost", "CatBoost"),
    ("extratrees", "ExtraTrees"),
    ("logistic_ridge", "L2 Logistic Regression"),
    ("mlp_nn", "MLP Neural Net"),
]
ALL_MODELS = ML_MODELS + [("none_rules_only", "Rules Only (No ML)")]

EXIT_MODES = ["fixed", "be_trail", "stepped_tp"]
EXIT_SPECS = {
    "fixed": "Mode A Fixed: SL -1.3x ATR (clamped 1.0%..3.5%), TP +2.6x ATR; 72h max hold",
    "be_trail": "Mode B BE+Trail: init -1.3x ATR; +1.5x -> BE +0.25%; +2.6x -> trail max(+1.8x, peak - 1.2x); 72h max hold",
    "stepped_tp": "Mode C Stepped Dynamic Target Raise: init -1.3x/+2.6x ATR; +2.0x -> SL +1.0x / TP +4.0x; +3.5x -> SL +2.4x / TP +6.0x; 72h max hold",
}

MAX_OPEN = 4
EQUITY_UTIL = 0.97
POS_FRAC = EQUITY_UTIL / MAX_OPEN  # 0.2425 (24.25% per position)
THR_GRID = [0.45, 0.50, 0.55, 0.60]

def ts_ms(y, mo, d, h=0):
    return int(datetime.datetime(y, mo, d, h, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)

END_MS = ts_ms(2026, 12, 21, 23)
VAL_START_MS = ts_ms(2025, 11, 1)
HOLDOUT_START_MS = ts_ms(2026, 8, 1)
FRESH_30D_MS = END_MS - 30 * 86400 * 1000
FRESH_14D_MS = END_MS - 14 * 86400 * 1000
FRESH_7D_MS = END_MS - 7 * 86400 * 1000

# Monthly OOS fold boundaries: 9 VAL folds + 5 HOLDOUT folds
FOLD_BOUNDS = [
    (ts_ms(2025, 11, 1), ts_ms(2025, 12, 1)),
    (ts_ms(2025, 12, 1), ts_ms(2026, 1, 1)),
    (ts_ms(2026, 1, 1), ts_ms(2026, 2, 1)),
    (ts_ms(2026, 2, 1), ts_ms(2026, 3, 1)),
    (ts_ms(2026, 3, 1), ts_ms(2026, 4, 1)),
    (ts_ms(2026, 4, 1), ts_ms(2026, 5, 1)),
    (ts_ms(2026, 5, 1), ts_ms(2026, 6, 1)),
    (ts_ms(2026, 6, 1), ts_ms(2026, 7, 1)),
    (ts_ms(2026, 7, 1), ts_ms(2026, 8, 1)),
    # Holdout folds:
    (ts_ms(2026, 8, 1), ts_ms(2026, 9, 1)),
    (ts_ms(2026, 9, 1), ts_ms(2026, 10, 1)),
    (ts_ms(2026, 10, 1), ts_ms(2026, 11, 1)),
    (ts_ms(2026, 11, 1), ts_ms(2026, 12, 1)),
    (ts_ms(2026, 12, 1), END_MS),
]

PERIOD_BUCKETS = [
    ("2025_NovDec", ts_ms(2025, 11, 1), ts_ms(2026, 1, 1)),
    ("2026_Q1", ts_ms(2026, 1, 1), ts_ms(2026, 4, 1)),
    ("2026_Q2", ts_ms(2026, 4, 1), ts_ms(2026, 7, 1)),
    ("2026_Jul", ts_ms(2026, 7, 1), ts_ms(2026, 8, 1)),
    ("2026_AugSep_HO", ts_ms(2026, 8, 1), ts_ms(2026, 10, 1)),
    ("2026_OctDec_HO", ts_ms(2026, 10, 1), END_MS),
]


def simulate_portfolio_detailed(
    df: pd.DataFrame,
    exit_col: str,
    ret_col: str,
    fund_col: str,
    start_equity: float = 1000.0,
    pos_frac: float = POS_FRAC,
    max_open: int = MAX_OPEN,
    fee_delta_pct: float = 0.0,
    return_trades: bool = False,
) -> dict:
    """
    Realistic concurrent-slot compounding simulation:
    - Each opened trade allocates pos_frac * current_equity (19.4% of equity, max 5 open = 97% utilized)
    - Max 1 concurrent position per symbol
    - Compounding on realized equity as trades close
    """
    if df is None or len(df) == 0:
        out = {
            "trades": 0, "wr": 0.0, "cum_net": 0.0, "end_equity": round(start_equity, 2),
            "pf": 0.0, "max_dd": 0.0, "funding_pct_sum": 0.0,
            "long_trades": 0, "long_wr": 0.0, "long_pnl_pct": 0.0,
            "short_trades": 0, "short_wr": 0.0, "short_pnl_pct": 0.0,
        }
        if return_trades:
            out["taken_trades"] = []
        return out

    sdf = df.sort_values("entry_time_ms")
    equity = float(start_equity)
    peak = equity
    max_dd = 0.0
    active = []  # (exit_time_ms, symbol, stake_usdc, ret_pct, direction, fund_pct)
    taken = []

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
        # Close finished trades strictly before/at t_in in chronological exit order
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

        if len(active) >= max_open:
            continue
        sym = sym_arr[i]
        if any(a[1] == sym for a in active):
            continue

        stake = equity * pos_frac
        ret_pct = float(ret_arr[i]) + fee_delta_pct
        fund_pct = float(fun_arr[i])
        d_val = int(dir_arr[i])
        ex_ms = int(tex_arr[i])
        active.append((ex_ms, sym, stake, ret_pct, d_val, fund_pct))
        taken.append((ret_pct, d_val, fund_pct, sym, t_in, ex_ms, float(px_arr[i]), float(sl_arr[i]), float(tp_arr[i])))

    # Close remaining trades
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
            "trades": 0, "wr": 0.0, "cum_net": 0.0, "end_equity": round(start_equity, 2),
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

    wins = rets[rets > 0]
    losses = rets[rets < 0]
    wr = float((rets > 0).mean() * 100.0)
    gw = float(wins.sum()) if len(wins) else 0.0
    gl = float(abs(losses.sum())) if len(losses) else 0.0
    pf = (gw / gl) if gl > 1e-9 else (10.0 if gw > 0 else 0.0)
    cum_net = (equity / start_equity - 1.0) * 100.0

    # Long / short contribution (additive slot-weighted % of equity approximation + trade stats)
    l_mask = dirs == 1
    s_mask = dirs == -1
    l_rets = rets[l_mask]
    s_rets = rets[s_mask]
    l_pnl = float(np.sum(l_rets) * pos_frac) if len(l_rets) else 0.0
    s_pnl = float(np.sum(s_rets) * pos_frac) if len(s_rets) else 0.0

    out = {
        "trades": n,
        "wr": round(wr, 2),
        "cum_net": round(cum_net, 2),
        "end_equity": round(equity, 2),
        "pf": round(pf, 3),
        "max_dd": round(max_dd, 2),
        "funding_pct_sum": round(float(funs.sum() * pos_frac), 2),
        "long_trades": int(l_mask.sum()),
        "long_wr": round(float((l_rets > 0).mean() * 100.0), 2) if len(l_rets) else 0.0,
        "long_pnl_pct": round(l_pnl, 2),
        "short_trades": int(s_mask.sum()),
        "short_wr": round(float((s_rets > 0).mean() * 100.0), 2) if len(s_rets) else 0.0,
        "short_pnl_pct": round(s_pnl, 2),
    }
    if return_trades:
        out["taken_trades"] = [
            {
                "symbol": t[3], "direction": t[1], "entry_time_ms": t[4], "exit_time_ms": t[5],
                "entry_px": t[6], "sl_pct": t[7], "tp_pct": t[8], "net_ret": round(t[0], 4), "fund_pct": round(t[2], 4),
            }
            for t in taken
        ]
    return out


def val_score(m: dict) -> float:
    """Validation-only risk-adjusted composite score (never touches Holdout)."""
    if m["trades"] < 15:
        return -999.0
    dd = max(m["max_dd"], 8.0)
    if m["cum_net"] > 0:
        return float(m["cum_net"] * min(m["pf"], 3.0) / dd)
    return float(m["cum_net"] / dd)


def bootstrap_trades(rets: np.ndarray, pos_frac: float = POS_FRAC, n_boot: int = 5000, seed: int = 42) -> dict:
    if len(rets) < 5:
        return {"n": int(len(rets)), "net_ci95": [0.0, 0.0], "pf_ci95": [0.0, 0.0], "prob_positive": 0.0}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(rets), size=(n_boot, len(rets)))
    samp = rets[idx]  # (n_boot, n_trades)
    # Compounded equity across resampled trades
    eq = np.prod(1.0 + pos_frac * (samp / 100.0), axis=1)
    nets = (eq - 1.0) * 100.0
    gw = np.sum(np.where(samp > 0, samp, 0.0), axis=1)
    gl = np.sum(np.where(samp < 0, -samp, 0.0), axis=1)
    pfs = np.where(gl > 1e-9, gw / gl, np.where(gw > 0, 10.0, 0.0))
    return {
        "n": int(len(rets)),
        "net_median": round(float(np.median(nets)), 2),
        "net_ci95": [round(float(np.percentile(nets, 2.5)), 2), round(float(np.percentile(nets, 97.5)), 2)],
        "pf_ci95": [round(float(np.percentile(pfs, 2.5)), 3), round(float(np.percentile(pfs, 97.5)), 3)],
        "prob_positive": round(float((nets > 0).mean() * 100.0), 1),
    }


def walk_forward_predict(df: pd.DataFrame, model_id: str, exit_mode: str) -> np.ndarray:
    """
    Strictly causal monthly walk-forward OOS probability predictions with exact label purging:
    For fold [t0, t1), train ONLY on rows with exit_time_{mode} < t0.
    """
    n = len(df)
    probs = np.full(n, np.nan, dtype=np.float64)
    if model_id == "none_rules_only":
        probs[df["entry_time_ms"].values >= VAL_START_MS] = 1.0
        return probs

    X_all = df[FEATURE_COLS].to_numpy(dtype=np.float64)
    X_all = np.where(np.isfinite(X_all), X_all, np.nan)
    y_all = (df[f"net_{exit_mode}"].values > 0.0).astype(np.int32)
    tin = df["entry_time_ms"].values
    tex = df[f"exit_time_{exit_mode}"].values

    for f_start, f_end in FOLD_BOUNDS:
        te_mask = (tin >= f_start) & (tin < f_end)
        if not np.any(te_mask):
            continue
        # STRICT LABEL PURGING: only trades already exited before f_start
        tr_mask = tex < f_start
        n_tr = int(tr_mask.sum())
        if n_tr < 50:
            probs[te_mask] = 0.5
            continue
        y_tr = y_all[tr_mask]
        if y_tr.min() == y_tr.max():
            probs[te_mask] = float(y_tr[0])
            continue
        X_tr = X_all[tr_mask]
        X_te = X_all[te_mask]
        try:
            clf = make_model(model_id, n_jobs=1)
            clf.fit(X_tr, y_tr)
            probs[te_mask] = clf.predict_proba(X_te)[:, 1]
        except Exception:
            probs[te_mask] = 0.5

    return probs


def main():
    t0 = time.time()
    all_records = []
    # Keep OOS prediction tables for top finalists & previous winner for bootstrap/period/3s check
    pred_cache = {}

    for s_idx, (sid, sname) in enumerate(STRATEGIES, 1):
        ts_s = time.time()
        df = pd.read_parquet(os.path.join(DS_DIR, f"{sid}.parquet"))
        tin = df["entry_time_ms"].values
        val_mask = (tin >= VAL_START_MS) & (tin < HOLDOUT_START_MS)
        ho_mask = (tin >= HOLDOUT_START_MS) & (tin < END_MS)
        full_mask = (tin >= VAL_START_MS) & (tin < END_MS)
        f30_mask = (tin >= FRESH_30D_MS) & (tin < END_MS)
        f14_mask = (tin >= FRESH_14D_MS) & (tin < END_MS)
        f7_mask = (tin >= FRESH_7D_MS) & (tin < END_MS)

        for mid, mname in ALL_MODELS:
            for emode in EXIT_MODES:
                probs = walk_forward_predict(df, mid, emode)
                ex_col = f"exit_time_{emode}"
                ret_col = f"net_{emode}"
                fun_col = f"fund_{emode}"

                # 1) Select threshold STRICTLY on VAL
                if mid == "none_rules_only":
                    best_thr = 0.0
                    sub_val = df[val_mask]
                    best_val_m = simulate_portfolio_detailed(sub_val, ex_col, ret_col, fun_col, start_equity=1000.0)
                    best_vscore = val_score(best_val_m)
                else:
                    best_thr = 0.45
                    best_vscore = -1e9
                    best_val_m = None
                    fallback_m = None
                    for thr in THR_GRID:
                        sub_val = df[val_mask & (probs >= thr)]
                        m_val = simulate_portfolio_detailed(sub_val, ex_col, ret_col, fun_col, start_equity=1000.0)
                        if thr == 0.45:
                            fallback_m = m_val
                        if m_val["trades"] >= 30:
                            sc = val_score(m_val)
                            if sc > best_vscore:
                                best_vscore = sc
                                best_thr = thr
                                best_val_m = m_val
                    if best_val_m is None:
                        best_thr = 0.45
                        best_val_m = fallback_m
                        best_vscore = val_score(best_val_m)

                # 2) Frozen evaluation on HOLDOUT, Full OOS, and Fresh 30/14/7d (500 USDC start)
                sel_mask = (probs >= best_thr) if mid != "none_rules_only" else np.ones(len(df), dtype=bool)
                ho_m = simulate_portfolio_detailed(df[ho_mask & sel_mask], ex_col, ret_col, fun_col, start_equity=1000.0)
                full_m = simulate_portfolio_detailed(df[full_mask & sel_mask], ex_col, ret_col, fun_col, start_equity=1000.0)
                f30_m = simulate_portfolio_detailed(df[f30_mask & sel_mask], ex_col, ret_col, fun_col, start_equity=500.0)
                f14_m = simulate_portfolio_detailed(df[f14_mask & sel_mask], ex_col, ret_col, fun_col, start_equity=500.0)
                f7_m = simulate_portfolio_detailed(df[f7_mask & sel_mask], ex_col, ret_col, fun_col, start_equity=500.0)

                rec = {
                    "strategy_id": sid,
                    "strategy_name": sname,
                    "model_id": mid,
                    "model_name": mname,
                    "exit_mode": emode,
                    "is_ml": mid != "none_rules_only",
                    "val_thr": best_thr,
                    "val_score": round(best_vscore, 4),
                    "val": best_val_m,
                    "holdout": ho_m,
                    "full_oos": full_m,
                    "fresh_30d": f30_m,
                    "fresh_14d": f14_m,
                    "fresh_7d": f7_m,
                }
                all_records.append(rec)
                pred_cache[(sid, mid, emode)] = (probs, best_thr)

        print(f"[step2] ({s_idx:2d}/12) {sid:26s} done in {time.time() - ts_s:.1f}s (elapsed {time.time() - t0:.1f}s)", flush=True)

    # Rank ML combinations STRICTLY by val_score (Validation-only selection!)
    ml_recs = [r for r in all_records if r["is_ml"]]
    ml_recs.sort(key=lambda r: r["val_score"], reverse=True)
    for rank, r in enumerate(ml_recs, 1):
        r["val_rank"] = rank

    # Also compute Holdout rank across ML combos for rank stability analysis
    ho_sorted = sorted(ml_recs, key=lambda r: r["holdout"]["cum_net"], reverse=True)
    ho_rank_map = {(r["strategy_id"], r["model_id"], r["exit_mode"]): i + 1 for i, r in enumerate(ho_sorted)}
    for r in ml_recs:
        r["holdout_rank"] = ho_rank_map[(r["strategy_id"], r["model_id"], r["exit_mode"])]

    # Validation-to-Holdout Rank Stability across all 216 ML combinations
    val_scores = np.array([r["val_score"] for r in ml_recs])
    val_nets = np.array([r["val"]["cum_net"] for r in ml_recs])
    ho_nets = np.array([r["holdout"]["cum_net"] for r in ml_recs])
    ho_pfs = np.array([r["holdout"]["pf"] for r in ml_recs])

    sp_score = spearmanr(val_scores, ho_nets)
    kt_score = kendalltau(val_scores, ho_nets)
    sp_net = spearmanr(val_nets, ho_nets)
    kt_net = kendalltau(val_nets, ho_nets)

    rank_stability = {
        "n_ml_combos": len(ml_recs),
        "val_score_vs_holdout_net_spearman_rho": round(float(sp_score.statistic), 4),
        "val_score_vs_holdout_net_spearman_p": round(float(sp_score.pvalue), 6),
        "val_score_vs_holdout_net_kendall_tau": round(float(kt_score.statistic), 4),
        "val_score_vs_holdout_net_kendall_p": round(float(kt_score.pvalue), 6),
        "val_net_vs_holdout_net_spearman_rho": round(float(sp_net.statistic), 4),
        "val_net_vs_holdout_net_spearman_p": round(float(sp_net.pvalue), 6),
        "val_net_vs_holdout_net_kendall_tau": round(float(kt_net.statistic), 4),
        "val_net_vs_holdout_net_kendall_p": round(float(kt_net.pvalue), 6),
        "pct_ml_combos_positive_val": round(float((val_nets > 0).mean() * 100.0), 1),
        "pct_ml_combos_positive_holdout": round(float((ho_nets > 0).mean() * 100.0), 1),
        "top10_val_mean_holdout_net": round(float(np.mean([r["holdout"]["cum_net"] for r in ml_recs[:10]])), 2),
        "top20_val_mean_holdout_net": round(float(np.mean([r["holdout"]["cum_net"] for r in ml_recs[:20]])), 2),
        "all_ml_median_holdout_net": round(float(np.median(ho_nets)), 2),
    }

    # Detailed analysis for Top 5 by VAL + Top 3 by Holdout + Previous Winner (s10_supertrend_atr + logistic_ridge + stepped_tp)
    key_combos = []
    seen = set()
    for r in ml_recs[:5]:
        k = (r["strategy_id"], r["model_id"], r["exit_mode"])
        if k not in seen:
            key_combos.append(("top5_val", r))
            seen.add(k)
    prev_k = ("s10_supertrend_atr", "logistic_ridge", "stepped_tp")
    prev_rec = next(r for r in all_records if (r["strategy_id"], r["model_id"], r["exit_mode"]) == prev_k)
    if prev_k not in seen:
        key_combos.append(("prev_winner", prev_rec))
        seen.add(prev_k)

    # Also find best rules-only baseline on VAL
    ro_recs = [r for r in all_records if not r["is_ml"]]
    ro_recs.sort(key=lambda r: r["val_score"], reverse=True)

    detailed_finalists = []
    finalist_trades_14d = {}

    for tag, r in key_combos:
        sid, mid, emode = r["strategy_id"], r["model_id"], r["exit_mode"]
        df = pd.read_parquet(os.path.join(DS_DIR, f"{sid}.parquet"))
        probs, thr = pred_cache[(sid, mid, emode)]
        tin = df["entry_time_ms"].values
        sel = probs >= thr
        ex_col, ret_col, fun_col = f"exit_time_{emode}", f"net_{emode}", f"fund_{emode}"

        ho_det = simulate_portfolio_detailed(df[(tin >= HOLDOUT_START_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=1000.0, return_trades=True)
        full_det = simulate_portfolio_detailed(df[(tin >= VAL_START_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=1000.0, return_trades=True)
        f14_det = simulate_portfolio_detailed(df[(tin >= FRESH_14D_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=500.0, return_trades=True)

        # Live fee sensitivity (+0.010% per trade because live taker RT = 0.080% vs demo 0.090%)
        ho_live = simulate_portfolio_detailed(df[(tin >= HOLDOUT_START_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=1000.0, fee_delta_pct=0.010)
        full_live = simulate_portfolio_detailed(df[(tin >= VAL_START_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=1000.0, fee_delta_pct=0.010)

        # Period breakdown
        periods = {}
        for pname, p0, p1 in PERIOD_BUCKETS:
            pm = simulate_portfolio_detailed(df[(tin >= p0) & (tin < p1) & sel], ex_col, ret_col, fun_col, start_equity=1000.0)
            periods[pname] = {"trades": pm["trades"], "cum_net": pm["cum_net"], "pf": pm["pf"], "wr": pm["wr"], "max_dd": pm["max_dd"]}

        ho_rets = np.array([t["net_ret"] for t in ho_det["taken_trades"]], dtype=float)
        full_rets = np.array([t["net_ret"] for t in full_det["taken_trades"]], dtype=float)

        cid = f"{sid}__{mid}__{emode}"
        finalist_trades_14d[cid] = {
            "strategy_id": sid, "model_id": mid, "exit_mode": emode,
            "trades_14d": f14_det["taken_trades"],
        }
        detailed_finalists.append({
            "tag": tag,
            "val_rank": r.get("val_rank"),
            "holdout_rank": r.get("holdout_rank"),
            "strategy_id": sid,
            "strategy_name": r["strategy_name"],
            "model_id": mid,
            "model_name": r["model_name"],
            "exit_mode": emode,
            "val_thr": thr,
            "val_score": r["val_score"],
            "val": r["val"],
            "holdout": r["holdout"],
            "full_oos": r["full_oos"],
            "fresh_30d": r["fresh_30d"],
            "fresh_14d": r["fresh_14d"],
            "fresh_7d": r["fresh_7d"],
            "live_fee_holdout_net": ho_live["cum_net"],
            "live_fee_full_oos_net": full_live["cum_net"],
            "bootstrap_holdout": bootstrap_trades(ho_rets),
            "bootstrap_full_oos": bootstrap_trades(full_rets),
            "by_period": periods,
        })

    # Load baselines & data manifest
    with open(os.path.join(DS_DIR, "baselines.json")) as fp:
        baselines = json.load(fp)
    with open(os.path.join(BASE_DIR, "data", "manifest.json")) as fp:
        data_manifest = json.load(fp)

    runtime_sec = round(time.time() - t0, 1)
    winner = ml_recs[0]

    # Save proposed_winner.json in exact schema of active_winner.json (with extra metadata)
    proposed_winner = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tournament_id": "futures_top20_v1",
        "strategy_id": winner["strategy_id"],
        "strategy_name": winner["strategy_name"],
        "model_id": winner["model_id"],
        "model_name": winner["model_name"],
        "p1_cum_net": winner["val"]["cum_net"],
        "p1_pf": winner["val"]["pf"],
        "p2_cum_net": winner["holdout"]["cum_net"],
        "p2_pf": winner["holdout"]["pf"],
        "score": winner["val_score"],
        "exit_mode": winner["exit_mode"],
        "exit_mode_spec": EXIT_SPECS[winner["exit_mode"]],
        "val_thr": winner["val_thr"],
        "full_oos_cum_net": winner["full_oos"]["cum_net"],
        "full_oos_pf": winner["full_oos"]["pf"],
        "full_oos_max_dd": winner["full_oos"]["max_dd"],
        "holdout_max_dd": winner["holdout"]["max_dd"],
        "holdout_trades": winner["holdout"]["trades"],
    }
    with open(os.path.join(BASE_DIR, "proposed_winner.json"), "w") as fp:
        json.dump(proposed_winner, fp, indent=2)

    with open(os.path.join(BASE_DIR, "finalist_trades_14d.json"), "w") as fp:
        json.dump(finalist_trades_14d, fp, indent=2)

    full_results = {
        "tournament_id": "futures_top20_v1",
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "runtime_sec": runtime_sec,
        "setup": {
            "pairs_count": 20,
            "leverage": 1.0,
            "direction": "long_and_short",
            "equity_utilization": EQUITY_UTIL,
            "max_open_trades": MAX_OPEN,
            "pos_frac": POS_FRAC,
            "max_hold_hours": 72,
            "fee_demo_taker_rt_pct": 0.090,
            "fee_live_taker_rt_pct": 0.080,
            "slippage_rt_pct": 0.060,
            "total_non_funding_rt_cost_pct": 0.150,
            "funding": "actual fapi fundingRate with exact sign (-dir * rate)",
            "exit_sim_timeframe": "1m_conservative_sl_first",
            "val_window_utc": "2025-11-01 00:00 -> 2026-08-01 00:00 (9 monthly WF folds, purged)",
            "holdout_window_utc": "2026-08-01 00:00 -> 2026-12-21 23:00 (5 monthly WF folds, purged)",
            "fresh_windows_start_usdc": 500.0,
        },
        "data_manifest": data_manifest,
        "baselines": baselines,
        "rank_stability": rank_stability,
        "proposed_winner": proposed_winner,
        "detailed_finalists": detailed_finalists,
        "best_rules_only_top5": ro_recs[:5],
        "leaderboard_ml_top20": ml_recs[:20],
        "leaderboard_ml_all": ml_recs,
    }
    with open(os.path.join(BASE_DIR, "results.json"), "w") as fp:
        json.dump(full_results, fp, indent=2)

    print("\n================ TOURNAMENT COMPLETE ================")
    print(f"Runtime: {runtime_sec}s | ML combos: {len(ml_recs)} | Rules-only: {len(ro_recs)}")
    print("Rank Stability:", json.dumps(rank_stability, indent=2))
    print("\nTOP 5 (SELECTED STRICTLY ON VALIDATION):")
    for f in detailed_finalists:
        print(
            f"  [{f['tag']:11s}] #{f['val_rank']:3d}(HO#{f['holdout_rank']:3d}) "
            f"{f['strategy_id']:25s} + {f['model_id']:14s} + {f['exit_mode']:10s} (thr={f['val_thr']}) | "
            f"VAL: {f['val']['cum_net']:+6.2f}% (PF {f['val']['pf']:.2f}, DD {f['val']['max_dd']:.1f}%, N={f['val']['trades']}) | "
            f"HO: {f['holdout']['cum_net']:+6.2f}% (PF {f['holdout']['pf']:.2f}, DD {f['holdout']['max_dd']:.1f}%, N={f['holdout']['trades']}) | "
            f"FULL: {f['full_oos']['cum_net']:+6.2f}% | "
            f"30d:{f['fresh_30d']['cum_net']:+5.2f}% 14d:{f['fresh_14d']['cum_net']:+5.2f}% 7d:{f['fresh_7d']['cum_net']:+5.2f}%"
        )
    print("\nBEST RULES-ONLY TOP 3 (BY VAL):")
    for r in ro_recs[:3]:
        print(
            f"  {r['strategy_id']:25s} + {r['exit_mode']:10s} | "
            f"VAL: {r['val']['cum_net']:+6.2f}% (PF {r['val']['pf']:.2f}, N={r['val']['trades']}) | "
            f"HO: {r['holdout']['cum_net']:+6.2f}% (PF {r['holdout']['pf']:.2f}, N={r['holdout']['trades']}) | "
            f"FULL: {r['full_oos']['cum_net']:+6.2f}%"
        )


if __name__ == "__main__":
    main()
