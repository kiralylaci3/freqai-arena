#!/usr/bin/env python3
"""
ft20_worker.py - Distributed PostgreSQL lease-based worker for Top-20 USDC Perpetuals Arena.
Runs identically on Linux and Windows.
"""
import argparse
import io
import json
import os
import pathlib
import platform
import socket
import time
import numpy as np
import pandas as pd
import psycopg2
import psycopg2.extras

from ft20_core import (
    SYMBOLS, STRATEGIES,
    canonical_hash, connect_db, eval_single_fold, extract_pair_strategy, load_db_env,
)

BASE_DIR = pathlib.Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def set_low_priority():
    if os.name == "nt":
        try:
            import ctypes
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass
    else:
        try:
            os.nice(10)
        except Exception:
            pass


def run_parity_check():
    """Run 3 identical extract jobs + 3 identical eval jobs locally and print canonical SHA256 hashes."""
    feat = pd.read_parquet(DATA_DIR / "features_1h.parquet")
    out = {"extract": {}, "eval": {}}
    test_extracts = [
        ("ETHUSDC", "s10_supertrend_atr"),
        ("SOLUSDC", "s04_donchian_breakout"),
        ("DOGEUSDC", "s08_cs_momentum_leaders"),
    ]
    extracted_dfs = {}
    for sym, sid in test_extracts:
        m = feat[feat["symbol"] == sym].sort_values("close_time").reset_index(drop=True)
        df = extract_pair_strategy(sym, sid, m, str(DATA_DIR))
        extracted_dfs[(sym, sid)] = df
        # Hash summary + rounded key columns for OS/endian-safe deterministic comparison
        sig = {
            "rows": len(df),
            "entry_sum": int(df["entry_time_ms"].sum()) if len(df) else 0,
            "net_fixed_sum": round(float(df["net_fixed"].sum()), 4) if len(df) else 0.0,
            "net_be_sum": round(float(df["net_be_trail"].sum()), 4) if len(df) else 0.0,
            "net_step_sum": round(float(df["net_stepped_tp"].sum()), 4) if len(df) else 0.0,
        }
        out["extract"][f"{sym}__{sid}"] = {"hash": canonical_hash(sig), "sig": sig}

    # Build a small multi-symbol df for parity eval check across logistic_ridge, lightgbm, xgboost
    df_eval = pd.concat(list(extracted_dfs.values()), ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    for mid in ["logistic_ridge", "lightgbm", "xgboost"]:
        res = eval_single_fold(df_eval, mid, "stepped_tp", "2026-09")
        out["eval"][mid] = {"hash": canonical_hash(res), "n": len(res["probs"]), "mean_p": round(float(np.mean(res["probs"])), 5) if res["probs"] else 0.0}
    print(json.dumps(out, indent=2, sort_keys=True), flush=True)


def claim_job(conn, tid: str, stage: str, worker_id: str, lease_sec: int = 60):
    with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        # First reclaim any expired leases
        cur.execute("""
            UPDATE ft20_jobs
            SET status = 'pending', worker_id = NULL, lease_expires_at = NULL,
                error_msg = COALESCE(error_msg, '') || ' [lease_expired]'
            WHERE tournament_id = %s AND stage = %s AND status = 'running'
              AND lease_expires_at < NOW()
        """, (tid, stage))
        cur.execute("""
            WITH next_job AS (
                SELECT tournament_id, job_id
                FROM ft20_jobs
                WHERE tournament_id = %s AND stage = %s AND status = 'pending'
                ORDER BY job_id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE ft20_jobs j
            SET status = 'running',
                worker_id = %s,
                attempt = j.attempt + 1,
                started_at = NOW(),
                lease_expires_at = NOW() + (%s || ' seconds')::interval
            FROM next_job
            WHERE j.tournament_id = next_job.tournament_id AND j.job_id = next_job.job_id
            RETURNING j.job_id, j.stage, j.payload_json, j.attempt
        """, (tid, stage, worker_id, str(lease_sec)))
        row = cur.fetchone()
        return dict(row) if row else None


def has_incomplete(conn, tid: str, stage: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FROM ft20_jobs
            WHERE tournament_id = %s AND stage = %s AND status IN ('pending', 'running')
        """, (tid, stage))
        return cur.fetchone()[0] > 0


def run_worker(tid: str, stage: str, worker_id: str, lease_sec: int):
    set_low_priority()
    env = load_db_env()
    conn, host = connect_db(env)
    print(f"[worker {worker_id}] Connected to PG {host} | tid={tid} | stage={stage}", flush=True)

    feat_by_sym = None
    strat_cache = {}
    done_cnt = 0
    t_start = time.time()

    if stage == "extract":
        feat_all = pd.read_parquet(DATA_DIR / "features_1h.parquet")
        feat_by_sym = {s: g.sort_values("close_time").reset_index(drop=True) for s, g in feat_all.groupby("symbol")}

    while True:
        try:
            job = claim_job(conn, tid, stage, worker_id, lease_sec)
        except Exception:
            time.sleep(1.0)
            conn, _ = connect_db(env)
            continue

        if job is None:
            if not has_incomplete(conn, tid, stage):
                break
            time.sleep(1.0)
            continue

        jid = job["job_id"]
        payload = json.loads(job["payload_json"])
        tj0 = time.time()

        try:
            if stage == "extract":
                sym = payload["symbol"]
                sid = payload["strategy_id"]
                df = extract_pair_strategy(sym, sid, feat_by_sym[sym], str(DATA_DIR))
                buf = io.BytesIO()
                df.to_parquet(buf, index=False)
                pbytes = buf.getvalue()
                sig = {
                    "rows": len(df),
                    "entry_sum": int(df["entry_time_ms"].sum()) if len(df) else 0,
                    "net_fixed_sum": round(float(df["net_fixed"].sum()), 4) if len(df) else 0.0,
                    "net_be_sum": round(float(df["net_be_trail"].sum()), 4) if len(df) else 0.0,
                    "net_step_sum": round(float(df["net_stepped_tp"].sum()), 4) if len(df) else 0.0,
                }
                rhash = canonical_hash(sig)
                dur_ms = int((time.time() - tj0) * 1000)
                with conn, conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO ft20_extract_blobs (tournament_id, strategy_id, symbol, row_count, result_hash, parquet_bytes)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (tournament_id, strategy_id, symbol)
                        DO UPDATE SET row_count=EXCLUDED.row_count, result_hash=EXCLUDED.result_hash, parquet_bytes=EXCLUDED.parquet_bytes
                    """, (tid, sid, sym, len(df), rhash, psycopg2.Binary(pbytes)))
                    cur.execute("""
                        UPDATE ft20_jobs
                        SET status='done', finished_at=NOW(), duration_ms=%s, result_hash=%s, result_json=%s
                        WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s
                    """, (dur_ms, rhash, json.dumps(sig), tid, jid, worker_id, job["attempt"]))

            elif stage == "eval":
                sid = payload["strategy_id"]
                mid = payload["model_id"]
                emode = payload["exit_mode"]
                fid = payload["fold_id"]
                if sid not in strat_cache:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT symbol, parquet_bytes FROM ft20_extract_blobs
                            WHERE tournament_id=%s AND strategy_id=%s ORDER BY symbol
                        """, (tid, sid))
                        parts = [pd.read_parquet(io.BytesIO(bytes(b))) for _, b in cur.fetchall()]
                    strat_cache[sid] = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
                res = eval_single_fold(strat_cache[sid], mid, emode, fid)
                rhash = canonical_hash(res)
                dur_ms = int((time.time() - tj0) * 1000)
                with conn, conn.cursor() as cur:
                    cur.execute("""
                        UPDATE ft20_jobs
                        SET status='done', finished_at=NOW(), duration_ms=%s, result_hash=%s, result_json=%s
                        WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s
                    """, (dur_ms, rhash, json.dumps(res, separators=(",", ":")), tid, jid, worker_id, job["attempt"]))

            done_cnt += 1
            if done_cnt % 50 == 0:
                print(f"[worker {worker_id}] stage={stage} done={done_cnt} elapsed={time.time() - t_start:.1f}s", flush=True)

        except Exception as e:
            with conn, conn.cursor() as cur:
                cur.execute("""
                    UPDATE ft20_jobs
                    SET status='pending', worker_id=NULL, lease_expires_at=NULL,
                        error_msg=LEFT(COALESCE(error_msg,'') || ' [' || %s || ']', 1000)
                    WHERE tournament_id=%s AND job_id=%s
                """, (str(e), tid, jid))
            time.sleep(0.5)

    conn.close()
    print(f"[worker {worker_id}] FINISHED stage={stage} | jobs_done={done_cnt} in {time.time() - t_start:.1f}s", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tournament-id", default="futures_top20_v1")
    ap.add_argument("--stage", choices=["extract", "eval"], default="extract")
    ap.add_argument("--worker-id", default=f"{socket.gethostname()}-{os.getpid()}")
    ap.add_argument("--lease-sec", type=int, default=60)
    ap.add_argument("--parity-check", action="store_true")
    args = ap.parse_args()

    if args.parity_check:
        run_parity_check()
    else:
        run_worker(args.tournament_id, args.stage, args.worker_id, args.lease_sec)


if __name__ == "__main__":
    main()
