#!/usr/bin/env python3
"""
Fresh 30d / 14d / 7d Strictly Causal Dynamic Exit Validation on Ubuntu Server.
1. Updates a clean copy of ~/freqtrade/arena/data -> ~/freqtrade/arena/data_fresh
   with the latest closed Binance Spot 15m candles (public REST API, no keys).
2. Evaluates #1 (s10_supertrend_atr + logistic_ridge) and #2 (s04_donchian_breakout + xgboost)
   on fresh 30-day, 14-day, and 7-day windows ending at the latest closed candle.
3. Zero leakage: train & validation only use signals whose Mode-A exit_time_ms <= window_start_ms
   (split 75% Train / 25% Val chronologically, matching the Arena 3:1 ratio).
4. Portfolio sim: 500.00 USDC start, 12% equity/pos compounding, max 5 concurrent, max 1/symbol,
   0.2% round-trip fee, 72h max horizon, conservative same-bar SL-first.
"""
import concurrent.futures
import glob
import json
import os
import pathlib
import shutil
import sys
import time
import urllib.request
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

PAIRS_TO_TEST = [
    ("s10_supertrend_atr", "logistic_ridge", "#1 SuperTrend + Logistic"),
    ("s04_donchian_breakout", "xgboost", "#2 Donchian + XGBoost"),
]

WINDOWS_DAYS = [30, 14, 7]
START_EQUITY = 500.0
POS_FRAC = 0.12
MAX_OPEN = 5
BUDAPEST = ZoneInfo("Europe/Budapest")


def fetch_klines(symbol: str, start_ms: int, end_ms: int):
    url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=15m&startTime={start_ms}&endTime={end_ms}&limit=1000"
    req = urllib.request.Request(url, headers={"User-Agent": "GrokBot-Arena/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data


def update_one_symbol(src_path: str, dst_path: str, now_closed_ms: int):
    sym = os.path.basename(src_path).replace("_15m.csv.gz", "")
    df = pd.read_csv(src_path)
    last_open = int(df["open_time"].iloc[-1])
    next_start = last_open + 900_000  # +15m
    added = 0
    if next_start <= now_closed_ms - 900_000 + 1:
        try:
            raw = fetch_klines(sym, next_start, now_closed_ms)
            rows = []
            for k in raw:
                ot = int(k[0])
                ct = int(k[6])
                if ct <= now_closed_ms and ot > last_open:
                    rows.append({
                        "open_time": ot,
                        "open": float(k[1]),
                        "high": float(k[2]),
                        "low": float(k[3]),
                        "close": float(k[4]),
                        "volume": float(k[5]),
                        "close_time": ct,
                        "quote_volume": float(k[7]),
                    })
            if rows:
                df = pd.concat([df, pd.DataFrame(rows)], ignore_index=True)
                df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
                added = len(rows)
        except Exception as e:
            shutil.copy2(src_path, dst_path)
            return sym, added, int(df["close_time"].iloc[-1]), f"warn: {e}"
    df.to_csv(dst_path, index=False, compression="gzip")
    return sym, added, int(df["close_time"].iloc[-1]), "ok"


def prepare_fresh_data(src_dir: pathlib.Path, dst_dir: pathlib.Path):
    dst_dir.mkdir(parents=True, exist_ok=True)
    # Latest closed 15m bar close_time_ms: floor(now_utc / 15m) * 15m - 1
    now_ms = int(time.time() * 1000)
    latest_closed_close_ms = (now_ms // 900_000) * 900_000 - 1

    src_files = sorted(glob.glob(str(src_dir / "*_15m.csv.gz")))
    total_added = 0
    max_close_ms = 0
    warns = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = []
        for sf in src_files:
            df_dst = str(dst_dir / os.path.basename(sf))
            futs.append(ex.submit(update_one_symbol, sf, df_dst, latest_closed_close_ms))
        for f in concurrent.futures.as_completed(futs):
            sym, added, c_ms, status = f.result()
            total_added += added
            if c_ms > max_close_ms:
                max_close_ms = c_ms
            if status != "ok":
                warns.append(f"{sym}: {status}")

    return len(src_files), total_added, max_close_ms, warns


def eval_15m_all_modes(c15, h15, l15, ct15, idx15: int, direction: int, sl_pct: float, tp_pct: float):
    """
    Strictly causal 15m bar-by-bar simulation for Modes A, B, and C.
    Conservative same-bar rule: ALWAYS check current SL first before TP or updating trailing/step levels.
    """
    n15 = len(c15)
    max_step = min(MAX_HOLD_15M, n15 - 1 - idx15)
    if max_step < 4:
        return None

    entry_px = float(c15[idx15])
    atr_eff = sl_pct / SL_ATR_MULT  # sl_pct / 1.3; 2.6 * atr_eff == tp_pct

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

    # --- Mode B: Breakeven + Trailing (no fixed cap, 72h max horizon) ---
    # Initial SL = -1.3x ATR.
    # At +1.5x ATR -> SL = max(SL, +0.25% gross buffer to cover 0.2% RT fee).
    # At +2.6x ATR -> SL = max(SL, +1.8x ATR, peak_fav - 1.2x ATR).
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
        if peak_fav >= be_trig and 0.25 > sl_b:
            sl_b = 0.25
        if peak_fav >= tr_trig:
            cand = max(tr_lock, peak_fav - tr_dist)
            if cand > sl_b:
                sl_b = cand

    # --- Mode C: Stepped Dynamic Target Raise ---
    # Initial SL = -1.3x ATR, TP = +2.6x ATR.
    # At +2.0x ATR -> SL = +1.0x ATR, TP = +4.0x ATR.
    # At +3.5x ATR -> SL = +2.4x ATR, TP = +6.0x ATR.
    sl_c = -sl_pct
    tp_c = tp_pct
    stage = 0
    s1_trig = 2.0 * atr_eff
    s1_sl = 1.0 * atr_eff
    s1_tp = 4.0 * atr_eff
    s2_trig = 3.5 * atr_eff
    s2_sl = 2.4 * atr_eff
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


def simulate_portfolio_usdc(df: pd.DataFrame, exit_col: str, ret_col: str, start_equity: float = START_EQUITY) -> dict:
    if df is None or len(df) == 0:
        return {
            "trades": 0, "wr": 0.0, "cum_net": 0.0, "end_usdc": round(start_equity, 2),
            "pf": 0.0, "max_dd": 0.0, "avg_ret": 0.0,
        }

    sdf = df.sort_values("entry_time_ms")
    equity = float(start_equity)
    peak = float(start_equity)
    max_dd = 0.0
    active = []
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

        r_val = float(ret_arr[k])
        active.append((int(ex_arr[k]), sym, r_val))
        taken_rets.append(r_val)

    for ex_t, s_open, r_pct in sorted(active, key=lambda x: x[0]):
        equity *= 1.0 + POS_FRAC * (r_pct / 100.0)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

    n = len(taken_rets)
    if n == 0:
        return {
            "trades": 0, "wr": 0.0, "cum_net": 0.0, "end_usdc": round(start_equity, 2),
            "pf": 0.0, "max_dd": 0.0, "avg_ret": 0.0,
        }

    arr = np.array(taken_rets, dtype=float)
    wins = arr[arr > 0]
    losses = arr[arr < 0]
    wr = float((arr > 0).mean() * 100.0)
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(abs(losses.sum())) if len(losses) else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (10.0 if gross_win > 0 else 0.0)
    cum_net = float((equity / start_equity - 1.0) * 100.0)
    return {
        "trades": int(n),
        "wr": round(wr, 2),
        "cum_net": round(cum_net, 2),
        "end_usdc": round(equity, 2),
        "pf": round(min(pf, 10.0), 4),
        "max_dd": round(max_dd, 2),
        "avg_ret": round(float(arr.mean()), 4),
    }


def evaluate_fresh_window(df: pd.DataFrame, model_id: str, window_days: int, end_ms: int, n_jobs: int = 1) -> dict:
    start_ms = end_ms - window_days * 86_400_000
    # Strict zero-leakage split: train/val only on signals completely resolved BEFORE start_ms
    pre = df[df["exit_time_a"] <= start_ms].sort_values("entry_time_ms").reset_index(drop=True)
    te = df[df["entry_time_ms"] >= start_ms].sort_values("entry_time_ms").reset_index(drop=True)

    i_tr = int(len(pre) * 0.75)
    tr, va = pre.iloc[:i_tr], pre.iloc[i_tr:]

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

    min_val_trades = max(20, int(len(va) * 0.12))
    best_thr = float(np.quantile(p_va, 0.30))
    best_val_score = -1e9
    for q in np.linspace(0.15, 0.80, 14):
        thr = float(np.quantile(p_va, q))
        sub_va = va[p_va >= thr]
        if len(sub_va) < min_val_trades:
            continue
        s = simulate_portfolio_usdc(sub_va, "exit_time_a", "net_ret_a")
        if s["trades"] < min_val_trades:
            continue
        val_score = s["pf"] * 10.0 + s["cum_net"] - 0.3 * s["max_dd"]
        if val_score > best_val_score:
            best_val_score = val_score
            best_thr = thr

    sub_te = te[p_te >= best_thr] if len(te) > 0 else te
    modes = {
        "mode_a_fixed": simulate_portfolio_usdc(sub_te, "exit_time_a", "net_ret_a"),
        "mode_b_be_trail": simulate_portfolio_usdc(sub_te, "exit_time_b", "net_ret_b"),
        "mode_c_stepped": simulate_portfolio_usdc(sub_te, "exit_time_c", "net_ret_c"),
    }
    return {
        "window_days": window_days,
        "window_start_budapest": datetime.fromtimestamp(start_ms / 1000.0, tz=BUDAPEST).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "window_end_budapest": datetime.fromtimestamp(end_ms / 1000.0, tz=BUDAPEST).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "train_signals": int(len(tr)),
        "val_signals": int(len(va)),
        "oos_signals": int(len(te)),
        "oos_filtered": int(len(sub_te)),
        "auc": round(auc_te, 4),
        "val_threshold": round(best_thr, 4),
        "modes": modes,
    }


def main():
    t0 = time.perf_counter()
    src_dir = HERE / "data"
    dst_dir = HERE / "data_fresh"

    print("[fresh] Updating fresh 15m candles from Binance public API -> data_fresh/ ...", flush=True)
    n_syms, total_added, max_close_ms, warns = prepare_fresh_data(src_dir, dst_dir)
    latest_dt_utc = datetime.fromtimestamp(max_close_ms / 1000.0, tz=timezone.utc)
    latest_dt_bp = latest_dt_utc.astimezone(BUDAPEST)
    print(f"[fresh] Symbols: {n_syms} | New 15m bars added: {total_added} | Latest closed bar: {latest_dt_bp.strftime('%Y-%m-%d %H:%M:%S %Z')} (UTC: {latest_dt_utc.strftime('%Y-%m-%d %H:%M:%S UTC')})", flush=True)
    if warns:
        print(f"[fresh] Warnings ({len(warns)}): {warns[:5]}", flush=True)

    t_data = time.perf_counter()
    md = PeriodMarketData(str(dst_dir), "Fresh (May26-Dec21 2026)")
    data_s = round(time.perf_counter() - t_data, 2)
    print(f"[fresh] Loaded {len(md.symbols)} symbols & built causal features in {data_s:.2f}s", flush=True)

    results = []
    for sid, mid, label in PAIRS_TO_TEST:
        df = extract_dataset_3modes(md, sid)
        pair_res = {
            "label": label,
            "strategy_id": sid,
            "model_id": mid,
            "total_signals_in_dataset": int(len(df)),
            "windows": {},
        }
        print(f"\n=== {label} ({sid} + {mid}) | total signals={len(df)} ===", flush=True)
        for wd in WINDOWS_DAYS:
            wres = evaluate_fresh_window(df, mid, wd, max_close_ms, n_jobs=1)
            pair_res["windows"][f"{wd}d"] = wres
            print(f"  [{wd:2d}d] ({wres['window_start_budapest']} -> {wres['window_end_budapest']}) | train={wres['train_signals']} val={wres['val_signals']} oos={wres['oos_signals']} filt={wres['oos_filtered']} AUC={wres['auc']:.4f}", flush=True)
            for mkey, mlabel in [("mode_a_fixed", "Mode A Fixed   "), ("mode_b_be_trail", "Mode B BE+Trail"), ("mode_c_stepped", "Mode C Stepped ")]:
                m = wres["modes"][mkey]
                print(
                    f"    {mlabel}: {m['end_usdc']:6.2f} USDC ({m['cum_net']:+6.2f}%) | PF={m['pf']:.3f} | WR={m['wr']:5.2f}% | MaxDD={m['max_dd']:5.2f}% | Trades={m['trades']:3d}",
                    flush=True,
                )
        results.append(pair_res)

    total_s = round(time.perf_counter() - t0, 2)
    payload = {
        "generated_at_budapest": datetime.now(tz=BUDAPEST).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "latest_candle_close_ms": max_close_ms,
        "latest_candle_close_budapest": latest_dt_bp.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "latest_candle_close_utc": latest_dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "symbols_loaded": len(md.symbols),
        "new_bars_fetched": total_added,
        "spec": {
            "start_equity_usdc": START_EQUITY,
            "fee_rt_pct": FEE_RT_PCT,
            "max_hold_15m": MAX_HOLD_15M,
            "pos_frac": POS_FRAC,
            "max_open": MAX_OPEN,
            "max_per_symbol": 1,
            "mode_b": "BE +0.25% at +1.5x ATR; trailing max(+1.8x ATR, peak - 1.2x ATR) at +2.6x ATR",
            "mode_c": "initial 1.3x/2.6x; +2.0x -> SL +1.0x TP 4.0x; +3.5x -> SL +2.4x TP 6.0x",
        },
        "elapsed_s": total_s,
        "results": results,
    }
    out_path = HERE / "results_fresh_30_14_7.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\n[fresh] Done in {total_s:.2f}s. Saved -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
