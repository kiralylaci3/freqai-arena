#!/usr/bin/env python3
"""
ft20_coordinator.py - PostgreSQL distributed coordinator for Top-20 USDC Perpetuals Arena.
Separate table namespace (ft20_*) keyed by --tournament-id so arena_v1 is untouched.
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import pathlib
import time
import urllib.request
import numpy as np
import pandas as pd
import psycopg2
import psycopg2.extras
from scipy.stats import spearmanr, kendalltau

from ft20_core import (
    ALL_MODELS, BASE_COST_RT_PCT, END_MS, EQUITY_UTIL, EXIT_MODES, EXIT_SPECS,
    FEE_DEMO_RT_PCT, FEE_LIVE_RT_PCT, FOLD_BOUNDS, FRESH_7D_MS, FRESH_14D_MS,
    FRESH_30D_MS, HOLDOUT_START_MS, LIVE_COST_RT_PCT, MAX_OPEN, ML_MODELS,
    MODEL_NAME, PAIRS, PERIOD_BUCKETS, POS_FRAC, SLIP_RT_PCT, STRATEGIES,
    STRAT_NAME, SYMBOLS, THR_GRID, VAL_START_MS,
    bootstrap_trades, calc_atr_pct, calc_ema, calc_rsi, calc_supertrend_dir,
    connect_db, load_db_env, simulate_portfolio, val_score,
)

BASE_DIR = pathlib.Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def ensure_schema(conn):
    with conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ft20_jobs (
                tournament_id   TEXT NOT NULL,
                job_id          TEXT NOT NULL,
                stage           TEXT NOT NULL,
                payload_json    TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                worker_id       TEXT,
                attempt         INT NOT NULL DEFAULT 0,
                started_at      TIMESTAMPTZ,
                finished_at     TIMESTAMPTZ,
                lease_expires_at TIMESTAMPTZ,
                duration_ms     INT,
                result_hash     TEXT,
                result_json     TEXT,
                error_msg       TEXT,
                PRIMARY KEY (tournament_id, job_id)
            );
            CREATE INDEX IF NOT EXISTS idx_ft20_jobs_claim
                ON ft20_jobs (tournament_id, stage, status, lease_expires_at);

            CREATE TABLE IF NOT EXISTS ft20_extract_blobs (
                tournament_id   TEXT NOT NULL,
                strategy_id     TEXT NOT NULL,
                symbol          TEXT NOT NULL,
                row_count       INT NOT NULL,
                result_hash     TEXT NOT NULL,
                parquet_bytes   BYTEA NOT NULL,
                PRIMARY KEY (tournament_id, strategy_id, symbol)
            );
        """)


def resample_from_1m(ot, ct, o, h, l, c, v, qv, step_min: int) -> pd.DataFrame:
    bucket_ms = step_min * 60 * 1000
    buckets = (ot // bucket_ms) * bucket_ms
    df = pd.DataFrame({
        "bucket": buckets, "open_time": ot, "close_time": ct,
        "open": o.astype(np.float64), "high": h.astype(np.float64),
        "low": l.astype(np.float64), "close": c.astype(np.float64),
        "volume": v.astype(np.float64), "quote_volume": qv.astype(np.float64),
    })
    agg = df.groupby("bucket", sort=True).agg(
        open_time=("open_time", "first"), close_time=("close_time", "last"),
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), quote_volume=("quote_volume", "sum"),
        cnt=("close", "count"),
    )
    return agg[agg["cnt"] == step_min].drop(columns=["cnt"]).reset_index(drop=True)


def build_stage0_features():
    """Deterministic Stage 0: build 1h/4h/15m + cross-sectional features parquet, baselines, and exchange filters."""
    t0 = time.time()
    print("[coord] Building deterministic 1h/4h/15m + cross-sectional features...", flush=True)
    btc_k = np.load(DATA_DIR / "BTCUSDC_1m.npz")
    btc1h = resample_from_1m(
        btc_k["open_time"], btc_k["close_time"], btc_k["open"], btc_k["high"],
        btc_k["low"], btc_k["close"], btc_k["volume"], btc_k["quote_volume"], 60
    )
    btc1h["btc_ret_4h"] = (btc1h["close"] / btc1h["close"].shift(4) - 1.0) * 100.0
    btc1h["btc_ret_24h"] = (btc1h["close"] / btc1h["close"].shift(24) - 1.0) * 100.0
    btc1h["btc_ret_72h"] = (btc1h["close"] / btc1h["close"].shift(72) - 1.0) * 100.0
    btc1h_ref = btc1h[["close_time", "btc_ret_4h", "btc_ret_24h", "btc_ret_72h"]].sort_values("close_time")

    btc4 = resample_from_1m(
        btc_k["open_time"], btc_k["close_time"], btc_k["open"], btc_k["high"],
        btc_k["low"], btc_k["close"], btc_k["volume"], btc_k["quote_volume"], 240
    )
    b_e20 = calc_ema(btc4["close"], 20)
    b_e50 = calc_ema(btc4["close"], 50)
    btc4["btc_regime"] = np.where(
        (b_e20 > b_e50) & (btc4["close"] > b_e50), 1,
        np.where((b_e20 < b_e50) & (btc4["close"] < b_e50), -1, 0),
    )
    btc4_ref = btc4[["close_time", "btc_regime"]].sort_values("close_time")

    raw_frames = {}
    cs_list = []
    sym_1h = {}
    sym_fund = {}

    for sym in SYMBOLS:
        k = np.load(DATA_DIR / f"{sym}_1m.npz")
        f = np.load(DATA_DIR / f"{sym}_funding.npz")
        sym_fund[sym] = (f["funding_time"], f["funding_rate"])

        df15 = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 15)
        df15["rsi_15m"] = calc_rsi(df15["close"], 14)

        df1h = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 60)
        sym_1h[sym] = df1h[["close_time", "close"]].copy()

        c, h, l, o, v = df1h["close"], df1h["high"], df1h["low"], df1h["open"], df1h["volume"]
        df1h["ema20_1h"] = calc_ema(c, 20)
        df1h["ema50_1h"] = calc_ema(c, 50)
        df1h["ema_spread_1h"] = (df1h["ema20_1h"] - df1h["ema50_1h"]) / df1h["ema50_1h"] * 100.0
        df1h["px_vs_ema20_1h"] = (c - df1h["ema20_1h"]) / df1h["ema20_1h"] * 100.0
        df1h["ema20_slope_1h"] = (df1h["ema20_1h"] - df1h["ema20_1h"].shift(4)) / df1h["ema20_1h"].shift(4) * 100.0
        df1h["rsi_1h"] = calc_rsi(c, 14)
        df1h["rsi_1h_delta"] = df1h["rsi_1h"] - df1h["rsi_1h"].shift(1)
        df1h["atr_1h_pct"] = calc_atr_pct(h, l, c, 14)
        atr_abs = (df1h["atr_1h_pct"] / 100.0) * c

        df1h["vol_ratio_1h"] = v / v.rolling(20, min_periods=10).mean().replace(0, np.nan)
        qv24 = df1h["quote_volume"].rolling(24, min_periods=12).sum()
        qv7d = df1h["quote_volume"].rolling(168, min_periods=48).mean() * 24.0
        df1h["vol_surge_24h"] = qv24 / qv7d.replace(0, np.nan)

        df1h["ret_4h"] = (c / c.shift(4) - 1.0) * 100.0
        df1h["ret_24h"] = (c / c.shift(24) - 1.0) * 100.0
        df1h["ret_72h"] = (c / c.shift(72) - 1.0) * 100.0

        rng = (h - l).replace(0, np.nan)
        df1h["lwick"] = (np.minimum(o, c) - l) / rng
        df1h["uwick"] = (h - np.maximum(o, c)) / rng
        df1h["body_pct"] = (c - o) / o.replace(0, np.nan) * 100.0

        df1h["donch_hi20"] = h.shift(1).rolling(20, min_periods=20).max()
        df1h["donch_lo20"] = l.shift(1).rolling(20, min_periods=20).min()

        bb_mid = c.rolling(20, min_periods=20).mean()
        bb_std = c.rolling(20, min_periods=20).std()
        df1h["bb_upper"] = bb_mid + 2.0 * bb_std
        df1h["bb_lower"] = bb_mid - 2.0 * bb_std
        df1h["bb_width_pct"] = ((df1h["bb_upper"] - df1h["bb_lower"]) / bb_mid.replace(0, np.nan)) * 100.0
        df1h["bb_width_q25"] = df1h["bb_width_pct"].shift(1).rolling(100, min_periods=40).quantile(0.25)

        z_mean = c.rolling(48, min_periods=30).mean()
        z_std = c.rolling(48, min_periods=30).std().replace(0, np.nan)
        df1h["zscore_48"] = (c - z_mean) / z_std

        typ = (h + l + c) / 3.0
        vwap_num = (typ * v).rolling(24, min_periods=12).sum()
        vwap_den = v.rolling(24, min_periods=12).sum().replace(0, np.nan)
        df1h["vwap_24h"] = vwap_num / vwap_den
        df1h["vwap_dist_pct"] = (c - df1h["vwap_24h"]) / df1h["vwap_24h"].replace(0, np.nan) * 100.0

        df1h["st_dir"] = calc_supertrend_dir(h.values, l.values, c.values, atr_abs.values, 3.0)

        macd_line = calc_ema(c, 12) - calc_ema(c, 26)
        macd_sig = calc_ema(macd_line, 9)
        df1h["macd_hist"] = macd_line - macd_sig
        df1h["macd_hist_norm"] = df1h["macd_hist"] / c.replace(0, np.nan) * 100.0

        df1h["kc_upper"] = df1h["ema20_1h"] + 1.5 * atr_abs
        df1h["kc_lower"] = df1h["ema20_1h"] - 1.5 * atr_abs

        df4h = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 240)
        df4h["ema20_4h"] = calc_ema(df4h["close"], 20)
        df4h["ema50_4h"] = calc_ema(df4h["close"], 50)
        df4h["ema_spread_4h"] = (df4h["ema20_4h"] - df4h["ema50_4h"]) / df4h["ema50_4h"] * 100.0
        df4h["trend_4h"] = np.where(
            (df4h["ema20_4h"] > df4h["ema50_4h"]) & (df4h["close"] > df4h["ema50_4h"]), 1,
            np.where((df4h["ema20_4h"] < df4h["ema50_4h"]) & (df4h["close"] < df4h["ema50_4h"]), -1, 0),
        )
        bb4_m = df4h["close"].rolling(20, min_periods=20).mean()
        bb4_s = df4h["close"].rolling(20, min_periods=20).std()
        df4h["bb4_upper"] = bb4_m + 1.8 * bb4_s
        df4h["bb4_lower"] = bb4_m - 1.8 * bb4_s
        df4h_ref = df4h[["close_time", "ema_spread_4h", "trend_4h", "bb4_upper", "bb4_lower"]].sort_values("close_time")

        m = pd.merge_asof(df1h.sort_values("close_time"), df4h_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, btc1h_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, btc4_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, df15[["close_time", "rsi_15m"]].sort_values("close_time"), on="close_time", direction="backward")

        m["rs_btc_4h"] = m["ret_4h"] - m["btc_ret_4h"]
        m["rs_btc_24h"] = m["ret_24h"] - m["btc_ret_24h"]
        m["rs_btc_72h"] = m["ret_72h"] - m["btc_ret_72h"]

        raw_frames[sym] = m
        cs_list.append(m[["close_time", "ret_4h", "ret_24h", "ret_72h", "rsi_1h"]].assign(symbol=sym))

    cs_all = pd.concat(cs_list, ignore_index=True)
    for col in ["ret_4h", "ret_24h", "ret_72h", "rsi_1h"]:
        cs_all[f"cs_rank_{col}"] = cs_all.groupby("close_time")[col].rank(pct=True)

    feat_parts = []
    for sym in SYMBOLS:
        sub_cs = cs_all[cs_all["symbol"] == sym][
            ["close_time", "cs_rank_ret_4h", "cs_rank_ret_24h", "cs_rank_ret_72h", "cs_rank_rsi_1h"]
        ]
        m = raw_frames[sym].merge(sub_cs, on="close_time", how="left")
        m["symbol"] = sym
        feat_parts.append(m)

    feat_all = pd.concat(feat_parts, ignore_index=True)
    feat_path = DATA_DIR / "features_1h.parquet"
    feat_all.to_parquet(feat_path, index=False)
    feat_hash = hashlib.sha256(feat_path.read_bytes()).hexdigest()[:16]

    # Baselines (1x perp Buy-and-Hold including actual funding & RT cost)
    windows = {
        "full_oos": (VAL_START_MS, END_MS),
        "val": (VAL_START_MS, HOLDOUT_START_MS),
        "holdout": (HOLDOUT_START_MS, END_MS),
        "fresh_30d": (FRESH_30D_MS, END_MS),
        "fresh_14d": (FRESH_14D_MS, END_MS),
        "fresh_7d": (FRESH_7D_MS, END_MS),
    }
    baselines = {}
    for wname, (w0, w1) in windows.items():
        btc_sub = sym_1h["BTCUSDC"]
        btc_sub = btc_sub[(btc_sub["close_time"] >= w0) & (btc_sub["close_time"] <= w1)]
        p0, p1 = float(btc_sub["close"].iloc[0]), float(btc_sub["close"].iloc[-1])
        ft, fr = sym_fund["BTCUSDC"]
        i0 = int(np.searchsorted(ft, int(btc_sub["close_time"].iloc[0]), side="right"))
        i1 = int(np.searchsorted(ft, int(btc_sub["close_time"].iloc[-1]), side="right"))
        f_pct = float(-fr[i0:i1].sum() * 100.0) if i1 > i0 else 0.0
        btc_net = (p1 / p0 - 1.0) * 100.0 + f_pct - BASE_COST_RT_PCT

        ew_rets, ew_nobtc = [], []
        for sym, df in sym_1h.items():
            sub = df[(df["close_time"] >= w0) & (df["close_time"] <= w1)]
            if len(sub) < 24:
                continue
            sp0, sp1 = float(sub["close"].iloc[0]), float(sub["close"].iloc[-1])
            sft, sfr = sym_fund[sym]
            si0 = int(np.searchsorted(sft, int(sub["close_time"].iloc[0]), side="right"))
            si1 = int(np.searchsorted(sft, int(sub["close_time"].iloc[-1]), side="right"))
            sf_pct = float(-sfr[si0:si1].sum() * 100.0) if si1 > si0 else 0.0
            r = (sp1 / sp0 - 1.0) * 100.0 + sf_pct - BASE_COST_RT_PCT
            ew_rets.append(r)
            if sym != "BTCUSDC":
                ew_nobtc.append(r)
        baselines[wname] = {
            "btc_bh_net_pct": round(btc_net, 2),
            "ew_top20_bh_net_pct": round(float(np.mean(ew_rets)), 2),
            "ew_top19_nobtc_bh_net_pct": round(float(np.mean(ew_nobtc)), 2),
            "cash_net_pct": 0.0,
        }
    (DATA_DIR / "baselines.json").write_text(json.dumps(baselines, indent=2))

    # Fetch live Binance fapi exchangeInfo lot sizes & minNotional
    req = urllib.request.urlopen("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=15)
    ex_info = json.loads(req.read())
    sym_map = {s["symbol"]: s for s in ex_info["symbols"]}
    filters = {}
    for sym in SYMBOLS:
        s = sym_map[sym]
        lot = next(x for x in s["filters"] if x["filterType"] == "LOT_SIZE")
        mn = next((x for x in s["filters"] if x["filterType"] == "MIN_NOTIONAL"), {"notional": "5"})
        filters[sym] = {
            "stepSize": float(lot["stepSize"]),
            "minQty": float(lot["minQty"]),
            "minNotional": float(mn.get("notional", 5.0)),
        }
    (DATA_DIR / "exchange_filters.json").write_text(json.dumps(filters, indent=2))
    print(f"[coord] Stage 0 done in {time.time() - t0:.1f}s | features_1h.parquet sha256={feat_hash} | filters={len(filters)}", flush=True)


def init_tournament(tid: str):
    if not (DATA_DIR / "features_1h.parquet").exists():
        build_stage0_features()
    env = load_db_env()
    conn, host = connect_db(env)
    ensure_schema(conn)
    rows = []
    for sym in SYMBOLS:
        for sid, _ in STRATEGIES:
            jid = f"extract__{sym}__{sid}"
            payload = json.dumps({"symbol": sym, "strategy_id": sid}, sort_keys=True)
            rows.append((tid, jid, "extract", payload))
    with conn, conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO ft20_jobs (tournament_id, job_id, stage, payload_json) VALUES %s ON CONFLICT DO NOTHING",
            rows,
        )
    conn.close()
    print(f"[coord] Initialized tournament={tid} on PG {host}: {len(rows)} extract jobs ready.", flush=True)


def enqueue_eval(tid: str):
    env = load_db_env()
    conn, host = connect_db(env)
    with conn.cursor() as cur:
        cur.execute("SELECT status, COUNT(*) FROM ft20_jobs WHERE tournament_id=%s AND stage='extract' GROUP BY status", (tid,))
        st = dict(cur.fetchall())
    if st.get("done", 0) != len(SYMBOLS) * len(STRATEGIES):
        raise RuntimeError(f"Extract stage not complete for {tid}: {st}")

    rows = []
    for sid, _ in STRATEGIES:
        for mid, _ in ML_MODELS:
            for emode in EXIT_MODES:
                for fid, _, _ in FOLD_BOUNDS:
                    jid = f"eval__{sid}__{mid}__{emode}__{fid}"
                    payload = json.dumps({"strategy_id": sid, "model_id": mid, "exit_mode": emode, "fold_id": fid}, sort_keys=True)
                    rows.append((tid, jid, "eval", payload))
    with conn, conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO ft20_jobs (tournament_id, job_id, stage, payload_json) VALUES %s ON CONFLICT DO NOTHING",
            rows,
        )
    conn.close()
    print(f"[coord] Enqueued {len(rows)} eval jobs for tournament={tid}.", flush=True)


def aggregate(tid: str):
    t0 = time.time()
    env = load_db_env()
    conn, _ = connect_db(env)

    # Check completion & per-machine job stats
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT stage, status, COUNT(*) AS cnt
            FROM ft20_jobs WHERE tournament_id=%s GROUP BY stage, status ORDER BY stage, status
        """, (tid,))
        stage_counts = [dict(r) for r in cur.fetchall()]
        cur.execute("""
            SELECT stage, worker_id, COUNT(*) AS jobs_done,
                   SUM(attempt) AS total_attempts,
                   ROUND(AVG(duration_ms)::numeric, 1) AS avg_ms,
                   MIN(started_at) AS first_start, MAX(finished_at) AS last_end
            FROM ft20_jobs WHERE tournament_id=%s AND status='done'
            GROUP BY stage, worker_id ORDER BY stage, worker_id
        """, (tid,))
        worker_stats = []
        for r in cur.fetchall():
            d = dict(r)
            d["avg_ms"] = float(d["avg_ms"]) if d["avg_ms"] is not None else 0.0
            d["first_start"] = d["first_start"].isoformat() if d["first_start"] else None
            d["last_end"] = d["last_end"].isoformat() if d["last_end"] else None
            worker_stats.append(d)

        cur.execute("""
            SELECT MIN(started_at) AS t_start, MAX(finished_at) AS t_end,
                   COUNT(*) FILTER (WHERE attempt > 1) AS retried_jobs
            FROM ft20_jobs WHERE tournament_id=%s AND status='done'
        """, (tid,))
        span = dict(cur.fetchone())

    wall_sec = (span["t_end"] - span["t_start"]).total_seconds() if (span["t_start"] and span["t_end"]) else 0.0
    print(f"[agg] Stage counts: {stage_counts} | Wall time: {wall_sec:.1f}s | Retried: {span['retried_jobs']}", flush=True)

    # Load assembled strategy datasets from ft20_extract_blobs
    strat_dfs = {}
    with conn.cursor() as cur:
        for sid, _ in STRATEGIES:
            cur.execute("""
                SELECT symbol, parquet_bytes FROM ft20_extract_blobs
                WHERE tournament_id=%s AND strategy_id=%s ORDER BY symbol
            """, (tid, sid))
            parts = [pd.read_parquet(io.BytesIO(bytes(b))) for _, b in cur.fetchall()]
            df = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
            strat_dfs[sid] = df

    # Load all eval predictions from ft20_jobs
    pred_map = {}  # (sid, mid, emode) -> np.ndarray of probs
    with conn.cursor() as cur:
        cur.execute("""
            SELECT payload_json, result_json FROM ft20_jobs
            WHERE tournament_id=%s AND stage='eval' AND status='done'
        """, (tid,))
        for p_str, r_str in cur.fetchall():
            p = json.loads(p_str)
            r = json.loads(r_str)
            key = (p["strategy_id"], p["model_id"], p["exit_mode"])
            if key not in pred_map:
                pred_map[key] = np.full(len(strat_dfs[p["strategy_id"]]), np.nan, dtype=np.float64)
            arr = pred_map[key]
            idxs = r["indices"]
            if idxs:
                arr[idxs] = r["probs"]
    conn.close()

    ex_filters = json.loads((DATA_DIR / "exchange_filters.json").read_text())
    baselines = json.loads((DATA_DIR / "baselines.json").read_text())
    data_manifest = json.loads((DATA_DIR / "manifest.json").read_text())

    all_records = []
    chosen_thr = {}

    for sid, sname in STRATEGIES:
        df = strat_dfs[sid]
        tin = df["entry_time_ms"].values
        val_mask = (tin >= VAL_START_MS) & (tin < HOLDOUT_START_MS)
        ho_mask = (tin >= HOLDOUT_START_MS) & (tin < END_MS)
        full_mask = (tin >= VAL_START_MS) & (tin < END_MS)
        f30_mask = (tin >= FRESH_30D_MS) & (tin < END_MS)
        f14_mask = (tin >= FRESH_14D_MS) & (tin < END_MS)
        f7_mask = (tin >= FRESH_7D_MS) & (tin < END_MS)

        for mid, mname in ALL_MODELS:
            for emode in EXIT_MODES:
                ex_col, ret_col, fun_col = f"exit_time_{emode}", f"net_{emode}", f"fund_{emode}"
                if mid == "none_rules_only":
                    probs = np.where(tin >= VAL_START_MS, 1.0, np.nan)
                    best_thr = 0.0
                    best_val_m = simulate_portfolio(df[val_mask], ex_col, ret_col, fun_col, start_equity=1000.0)
                    best_vscore = val_score(best_val_m)
                else:
                    probs = pred_map[(sid, mid, emode)]
                    best_thr = 0.45
                    best_vscore = -1e9
                    best_val_m = None
                    fallback_m = None
                    for thr in THR_GRID:
                        m_val = simulate_portfolio(df[val_mask & (probs >= thr)], ex_col, ret_col, fun_col, start_equity=1000.0)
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

                chosen_thr[(sid, mid, emode)] = best_thr
                sel = (probs >= best_thr) if mid != "none_rules_only" else np.ones(len(df), dtype=bool)
                ho_m = simulate_portfolio(df[ho_mask & sel], ex_col, ret_col, fun_col, start_equity=1000.0)
                full_m = simulate_portfolio(df[full_mask & sel], ex_col, ret_col, fun_col, start_equity=1000.0)
                f30_m = simulate_portfolio(df[f30_mask & sel], ex_col, ret_col, fun_col, start_equity=500.0)
                f14_m = simulate_portfolio(df[f14_mask & sel], ex_col, ret_col, fun_col, start_equity=500.0)
                f7_m = simulate_portfolio(df[f7_mask & sel], ex_col, ret_col, fun_col, start_equity=500.0)

                all_records.append({
                    "strategy_id": sid, "strategy_name": sname,
                    "model_id": mid, "model_name": mname, "exit_mode": emode,
                    "is_ml": mid != "none_rules_only",
                    "val_thr": best_thr, "val_score": round(best_vscore, 4),
                    "val": best_val_m, "holdout": ho_m, "full_oos": full_m,
                    "fresh_30d": f30_m, "fresh_14d": f14_m, "fresh_7d": f7_m,
                })

    # STRICT VALIDATION-ONLY RANKING
    ml_recs = [r for r in all_records if r["is_ml"]]
    ml_recs.sort(key=lambda r: (r["val_score"], r["val"]["cum_net"]), reverse=True)
    for rank, r in enumerate(ml_recs, 1):
        r["val_rank"] = rank

    ho_sorted = sorted(ml_recs, key=lambda r: r["holdout"]["cum_net"], reverse=True)
    ho_rank_map = {(r["strategy_id"], r["model_id"], r["exit_mode"]): i + 1 for i, r in enumerate(ho_sorted)}
    for r in ml_recs:
        r["holdout_rank"] = ho_rank_map[(r["strategy_id"], r["model_id"], r["exit_mode"])]

    val_scores = np.array([r["val_score"] for r in ml_recs])
    val_nets = np.array([r["val"]["cum_net"] for r in ml_recs])
    ho_nets = np.array([r["holdout"]["cum_net"] for r in ml_recs])
    sp_s = spearmanr(val_scores, ho_nets)
    kt_s = kendalltau(val_scores, ho_nets)
    sp_n = spearmanr(val_nets, ho_nets)
    kt_n = kendalltau(val_nets, ho_nets)

    rank_stability = {
        "n_ml_combos": len(ml_recs),
        "val_score_vs_holdout_net_spearman_rho": round(float(sp_s.statistic), 4),
        "val_score_vs_holdout_net_spearman_p": round(float(sp_s.pvalue), 6),
        "val_score_vs_holdout_net_kendall_tau": round(float(kt_s.statistic), 4),
        "val_score_vs_holdout_net_kendall_p": round(float(kt_s.pvalue), 6),
        "val_net_vs_holdout_net_spearman_rho": round(float(sp_n.statistic), 4),
        "val_net_vs_holdout_net_spearman_p": round(float(sp_n.pvalue), 6),
        "pct_ml_combos_positive_val": round(float((val_nets > 0).mean() * 100.0), 1),
        "pct_ml_combos_positive_holdout": round(float((ho_nets > 0).mean() * 100.0), 1),
        "top10_val_mean_holdout_net": round(float(np.mean([r["holdout"]["cum_net"] for r in ml_recs[:10]])), 2),
        "top20_val_mean_holdout_net": round(float(np.mean([r["holdout"]["cum_net"] for r in ml_recs[:20]])), 2),
        "all_ml_median_holdout_net": round(float(np.median(ho_nets)), 2),
    }

    ro_recs = [r for r in all_records if not r["is_ml"]]
    ro_recs.sort(key=lambda r: r["val_score"], reverse=True)

    # Detailed finalists: Top 5 by VAL + previous winner (s10_supertrend_atr + logistic_ridge + stepped_tp)
    key_combos = []
    seen = set()
    for r in ml_recs[:5]:
        k = (r["strategy_id"], r["model_id"], r["exit_mode"])
        key_combos.append(("top5_val", r))
        seen.add(k)
    prev_k = ("s10_supertrend_atr", "logistic_ridge", "stepped_tp")
    prev_rec = next(r for r in all_records if (r["strategy_id"], r["model_id"], r["exit_mode"]) == prev_k)
    if prev_k not in seen:
        key_combos.append(("prev_winner", prev_rec))
        seen.add(prev_k)

    detailed_finalists = []
    finalist_trades_14d = {}

    for tag, r in key_combos:
        sid, mid, emode = r["strategy_id"], r["model_id"], r["exit_mode"]
        df = strat_dfs[sid]
        probs = pred_map[(sid, mid, emode)]
        thr = r["val_thr"]
        tin = df["entry_time_ms"].values
        sel = probs >= thr
        ex_col, ret_col, fun_col = f"exit_time_{emode}", f"net_{emode}", f"fund_{emode}"

        # Demo/Tournament 5-slot detailed
        ho_det = simulate_portfolio(df[(tin >= HOLDOUT_START_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=1000.0, return_trades=True)
        full_det = simulate_portfolio(df[(tin >= VAL_START_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=1000.0, return_trades=True)
        f14_det = simulate_portfolio(df[(tin >= FRESH_14D_MS) & (tin < END_MS) & sel], ex_col, ret_col, fun_col, start_equity=500.0, return_trades=True)

        # REAL LIVE-SIZE SETUP: 100 USDC start, max 3 positions (97%/3 = 32.33%), BTCUSDC excluded,
        # ETHUSDC min notional 20, other pairs 5, exact fapi lot sizes, live taker fee 0.04%/side (+0.010% delta vs demo) + slippage + real funding
        live_val = simulate_portfolio(
            df[(tin >= VAL_START_MS) & (tin < HOLDOUT_START_MS) & sel],
            ex_col, ret_col, fun_col, start_equity=100.0, equity_util=0.97, max_open=3,
            fee_delta_pct=0.010, exclude_symbols={"BTCUSDC"}, exchange_filters=ex_filters, return_trades=True
        )
        live_ho = simulate_portfolio(
            df[(tin >= HOLDOUT_START_MS) & (tin < END_MS) & sel],
            ex_col, ret_col, fun_col, start_equity=100.0, equity_util=0.97, max_open=3,
            fee_delta_pct=0.010, exclude_symbols={"BTCUSDC"}, exchange_filters=ex_filters, return_trades=True
        )
        live_full = simulate_portfolio(
            df[(tin >= VAL_START_MS) & (tin < END_MS) & sel],
            ex_col, ret_col, fun_col, start_equity=100.0, equity_util=0.97, max_open=3,
            fee_delta_pct=0.010, exclude_symbols={"BTCUSDC"}, exchange_filters=ex_filters, return_trades=True
        )

        # Period breakdown (5-slot base)
        periods = {}
        for pname, p0, p1 in PERIOD_BUCKETS:
            pm = simulate_portfolio(df[(tin >= p0) & (tin < p1) & sel], ex_col, ret_col, fun_col, start_equity=1000.0)
            periods[pname] = {"trades": pm["trades"], "cum_net": pm["cum_net"], "pf": pm["pf"], "wr": pm["wr"], "max_dd": pm["max_dd"]}

        def boot_of(det):
            eq_r = np.array([t["eq_ret_pct"] for t in det["taken_trades"]], dtype=float)
            tr_r = np.array([t["net_ret"] for t in det["taken_trades"]], dtype=float)
            return bootstrap_trades(eq_r, tr_r)

        cid = f"{sid}__{mid}__{emode}"
        finalist_trades_14d[cid] = {
            "strategy_id": sid, "model_id": mid, "exit_mode": emode,
            "trades_14d": f14_det["taken_trades"],
        }

        detailed_finalists.append({
            "tag": tag, "val_rank": r["val_rank"], "holdout_rank": r["holdout_rank"],
            "strategy_id": sid, "strategy_name": r["strategy_name"],
            "model_id": mid, "model_name": r["model_name"], "exit_mode": emode,
            "val_thr": thr, "val_score": r["val_score"],
            "val": r["val"], "holdout": r["holdout"], "full_oos": r["full_oos"],
            "fresh_30d": r["fresh_30d"], "fresh_14d": r["fresh_14d"], "fresh_7d": r["fresh_7d"],
            "bootstrap_holdout": boot_of(ho_det),
            "bootstrap_full_oos": boot_of(full_det),
            "by_period": periods,
            "live_100usdc_3pos_nobtc": {
                "val": {k: v for k, v in live_val.items() if k != "taken_trades"},
                "val_bootstrap": boot_of(live_val),
                "holdout": {k: v for k, v in live_ho.items() if k != "taken_trades"},
                "holdout_bootstrap": boot_of(live_ho),
                "full_oos": {k: v for k, v in live_full.items() if k != "taken_trades"},
                "full_oos_bootstrap": boot_of(live_full),
            },
        })

    winner = ml_recs[0]
    proposed_winner = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tournament_id": tid,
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

    out_prefix = BASE_DIR / (f"results_{tid}.json" if tid != "futures_top20_v1" else "results.json")
    pw_path = BASE_DIR / (f"proposed_winner_{tid}.json" if tid != "futures_top20_v1" else "proposed_winner.json")
    pw_path.write_text(json.dumps(proposed_winner, indent=2))
    (BASE_DIR / f"finalist_trades_14d_{tid}.json").write_text(json.dumps(finalist_trades_14d, indent=2))

    full_results = {
        "tournament_id": tid,
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "distributed_wall_sec": round(wall_sec, 1),
        "aggregate_sec": round(time.time() - t0, 1),
        "retried_jobs": int(span["retried_jobs"] or 0),
        "worker_stats": worker_stats,
        "setup": {
            "pairs_count": 20, "leverage": 1.0, "direction": "long_and_short",
            "equity_utilization": EQUITY_UTIL, "max_open_trades": MAX_OPEN, "pos_frac": POS_FRAC,
            "max_hold_hours": 72,
            "fee_demo_taker_rt_pct": FEE_DEMO_RT_PCT, "fee_live_taker_rt_pct": FEE_LIVE_RT_PCT,
            "slippage_rt_pct": SLIP_RT_PCT,
            "base_non_funding_rt_cost_pct": BASE_COST_RT_PCT,
            "live_non_funding_rt_cost_pct": LIVE_COST_RT_PCT,
            "val_window_utc": "2025-11-01 00:00 -> 2026-10-01 00:00 (11 monthly WF folds, purged)",
            "holdout_window_utc": "2026-10-01 00:00 -> 2026-12-21 23:00 (3 monthly WF folds, purged, untouched until selection)",
            "live_size_setup": "100 USDC start, max 3 pos (97%/3=32.33%), BTCUSDC excluded, ETHUSDC min notional 20, others 5, exact Binance fapi lot sizes, live taker 0.04%/side + 0.03% slip/side + real funding",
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
    out_prefix.write_text(json.dumps(full_results, indent=2))
    print(f"[agg] Saved {out_prefix} and {pw_path.name} in {time.time() - t0:.1f}s", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tournament-id", default="futures_top20_v1")
    ap.add_argument("--stage0", action="store_true")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--enqueue-eval", action="store_true")
    ap.add_argument("--aggregate", action="store_true")
    args = ap.parse_args()

    if args.stage0:
        build_stage0_features()
    if args.init:
        init_tournament(args.tournament_id)
    if args.enqueue_eval:
        enqueue_eval(args.tournament_id)
    if args.aggregate:
        aggregate(args.tournament_id)


if __name__ == "__main__":
    main()
