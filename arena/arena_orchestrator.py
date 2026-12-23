#!/usr/bin/env python3
"""
arena_orchestrator.py — Always-on server-side Arena tournament orchestrator.

Watches registered tournaments in arena_tournaments:
  1. When all 'extract' jobs are 'done' and eval_spec_json is present and no 'eval' jobs exist yet,
     automatically enqueues the 'eval' stage jobs.
  2. When all 'eval' jobs are 'done' (and state != 'done'), automatically computes the evaluation
     and ranking (selection strictly on validation folds; holdout reported separately) and writes
     results_<tid>.json + proposed_winner_<tid>.json to ~/freqtrade/arena/results_auto/.
  3. NEVER touches active_winner.json, active_winner_futures.json, results.json, proposed_winner.json,
     the 8080 demo bot, or anything live.
"""
import datetime
import io
import json
import os
import pathlib
import signal
import sys
import time
import numpy as np
import pandas as pd
import psycopg2.extras

ARENA_DIR = pathlib.Path(__file__).resolve().parent
FT20_DIR = ARENA_DIR / "futures_top20"
OUT_DIR = ARENA_DIR / "results_auto"
OUT_DIR.mkdir(parents=True, exist_ok=True)

for p in (str(ARENA_DIR), str(FT20_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from arena_registry import load_db_env, connect_db, ensure_registry_schema
from arena_data_guard import extract_stage_ready, reject_stale_extracts
import ft20_core as ft20

RUNNING = True


def _stop(signum, frame):
    global RUNNING
    RUNNING = False


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


def set_low_priority():
    try:
        os.nice(10)
    except Exception:
        pass


def auto_enqueue_eval(conn, tid: str, eval_spec: dict):
    strategies = eval_spec["strategies"]
    models = eval_spec["models"]
    exit_modes = eval_spec["exit_modes"]
    folds = eval_spec["folds"]
    rows = []
    for sid in strategies:
        for mid in models:
            for emode in exit_modes:
                for fid in folds:
                    jid = f"eval__{sid}__{mid}__{emode}__{fid}"
                    payload = json.dumps({"strategy_id": sid, "model_id": mid, "exit_mode": emode, "fold_id": fid})
                    rows.append((tid, jid, "eval", payload))
    with conn, conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO ft20_jobs (tournament_id, job_id, stage, payload_json) VALUES %s ON CONFLICT DO NOTHING",
            rows,
            page_size=500,
        )
        cur.execute("UPDATE arena_tournaments SET state='evaluating' WHERE tournament_id=%s", (tid,))
    print(f"[orch] Auto-enqueued {len(rows)} eval jobs for {tid}", flush=True)


def auto_aggregate(conn, tid: str, code_set: str, xgb_pin_os: str):
    t0 = time.time()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT stage, worker_id, COUNT(*) AS jobs_done, SUM(attempt) AS total_attempts,
                   COUNT(*) FILTER (WHERE attempt > 1) AS retried_jobs,
                   SUM(duration_ms) AS busy_ms,
                   MIN(started_at) AS first_start, MAX(finished_at) AS last_end
            FROM ft20_jobs WHERE tournament_id=%s AND status='done'
            GROUP BY stage, worker_id ORDER BY stage, worker_id
        """, (tid,))
        worker_stats = []
        for r in cur.fetchall():
            d = dict(r)
            d["busy_ms"] = int(d["busy_ms"] or 0)
            d["first_start"] = d["first_start"].isoformat() if d["first_start"] else None
            d["last_end"] = d["last_end"].isoformat() if d["last_end"] else None
            worker_stats.append(d)

        cur.execute("""
            SELECT MIN(started_at) AS t_start, MAX(finished_at) AS t_end,
                   COUNT(*) FILTER (WHERE attempt > 1) AS retried_jobs
            FROM ft20_jobs WHERE tournament_id=%s AND status='done'
        """, (tid,))
        span = dict(cur.fetchone())

        cur.execute("""
            SELECT payload_json, result_json, worker_id, attempt, result_hash
            FROM ft20_jobs WHERE tournament_id=%s AND stage='eval' AND status='done'
        """, (tid,))
        eval_rows = cur.fetchall()

    wall_sec = (span["t_end"] - span["t_start"]).total_seconds() if (span["t_start"] and span["t_end"]) else 0.0

    # Group eval probabilities by (strategy_id, model_id, exit_mode)
    combos = {}
    sids_needed = set()
    for r in eval_rows:
        p = json.loads(r["payload_json"])
        res = json.loads(r["result_json"])
        key = (p["strategy_id"], p["model_id"], p["exit_mode"])
        sids_needed.add(p["strategy_id"])
        combos.setdefault(key, []).append((p["fold_id"], res))

    # Load strategy datasets from ft20_extract_blobs
    strat_dfs = {}
    with conn.cursor() as cur:
        for sid in sorted(sids_needed):
            cur.execute("""
                SELECT symbol, parquet_bytes FROM ft20_extract_blobs
                WHERE tournament_id=%s AND strategy_id=%s ORDER BY symbol
            """, (tid, sid))
            parts = [pd.read_parquet(io.BytesIO(bytes(b))) for _, b in cur.fetchall()]
            if parts:
                strat_dfs[sid] = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)

    # Evaluate each combo: select threshold strictly on validation folds (< HOLDOUT_START_MS), report holdout separately
    records = []
    for (sid, mid, emode), fold_list in sorted(combos.items()):
        df = strat_dfs.get(sid)
        if df is None or len(df) == 0:
            continue
        tin = df["entry_time_ms"].to_numpy()
        probs = np.full(len(df), np.nan, dtype=float)
        has_pred = np.zeros(len(df), dtype=bool)
        for fid, res in fold_list:
            idxs = res.get("indices", [])
            ps = res.get("probs", [])
            if idxs and ps:
                idx_arr = np.array(idxs, dtype=int)
                valid = idx_arr < len(df)
                idx_arr = idx_arr[valid]
                p_arr = np.array(ps, dtype=float)[valid]
                probs[idx_arr] = p_arr
                has_pred[idx_arr] = True
        val_mask = has_pred & (tin >= ft20.VAL_START_MS) & (tin < ft20.HOLDOUT_START_MS)
        ho_mask = has_pred & (tin >= ft20.HOLDOUT_START_MS)

        ex_col, ret_col, fun_col = f"exit_time_{emode}", f"net_{emode}", f"fund_{emode}"
        best_thr = 0.45
        best_score = -1e9
        best_val = None
        fallback_val = None
        for thr in ft20.THR_GRID:
            sel = val_mask & (probs >= thr)
            vm = ft20.simulate_portfolio(df[sel], ex_col, ret_col, fun_col, start_equity=1000.0)
            if thr == 0.45:
                fallback_val = vm
            if vm["trades"] >= 30:
                sc = ft20.val_score(vm)
                if sc > best_score:
                    best_score = sc
                    best_thr = thr
                    best_val = vm
        if best_val is None:
            best_thr = 0.45
            best_val = fallback_val if fallback_val is not None else ft20.simulate_portfolio(df[val_mask & (probs >= 0.45)], ex_col, ret_col, fun_col, start_equity=1000.0)
            best_score = ft20.val_score(best_val)

        ho_sel = ho_mask & (probs >= best_thr)
        ho_m = ft20.simulate_portfolio(df[ho_sel], ex_col, ret_col, fun_col, start_equity=1000.0)
        records.append({
            "strategy_id": sid,
            "model_id": mid,
            "exit_mode": emode,
            "val_thr": best_thr,
            "val_score": round(float(best_score), 4),
            "val": best_val,
            "holdout": ho_m,
        })

    records.sort(key=lambda x: (x["val_score"], x["val"]["cum_net"]), reverse=True)
    for idx, r in enumerate(records, 1):
        r["val_rank"] = idx

    winner = records[0] if records else None
    out_res = OUT_DIR / f"results_{tid}.json"
    out_pw = OUT_DIR / f"proposed_winner_{tid}.json"

    proposed = {
        "tournament_id": tid,
        "code_set": code_set,
        "xgb_pin_os": xgb_pin_os,
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "selection_rule": "validation_only_holdout_reported",
        "auto_applied_to_bot": False,
        "winner": winner,
    }
    full = {
        "tournament_id": tid,
        "code_set": code_set,
        "xgb_pin_os": xgb_pin_os,
        "generated_at_utc": proposed["generated_at_utc"],
        "distributed_wall_sec": round(wall_sec, 1),
        "aggregate_sec": round(time.time() - t0, 2),
        "retried_jobs": int(span["retried_jobs"] or 0),
        "worker_stats": worker_stats,
        "selection_rule": "validation_only_holdout_reported",
        "auto_applied_to_bot": False,
        "proposed_winner": proposed,
        "ranking": records,
    }
    out_pw.write_text(json.dumps(proposed, indent=2), encoding="utf-8")
    out_res.write_text(json.dumps(full, indent=2), encoding="utf-8")

    with conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE arena_tournaments
            SET state='done', result_path=%s, completed_at=NOW()
            WHERE tournament_id=%s
        """, (str(out_res), tid))
    print(f"[orch] Auto-aggregated {tid} -> {out_res.name} ({len(records)} combos, wall={wall_sec:.1f}s, agg={time.time()-t0:.2f}s)", flush=True)


def run_orchestrator(poll_sec: float = 3.0):
    set_low_priority()
    env = load_db_env()
    conn = None
    print(f"[orch] starting pid={os.getpid()} poll={poll_sec}s", flush=True)

    while RUNNING:
        if conn is None:
            try:
                conn, host = connect_db(env, timeout_sec=5)
                print(f"[orch] connected to PG {host}", flush=True)
            except Exception as e:
                time.sleep(5.0)
                continue

        try:
            with conn, conn.cursor() as rcur:
                rcur.execute("""
                    UPDATE ft20_jobs j
                    SET status = 'pending', worker_id = NULL, lease_expires_at = NULL,
                        error_msg = LEFT(COALESCE(j.error_msg, '') || ' [lease_expired]', 1000)
                    FROM arena_tournaments t
                    WHERE j.tournament_id = t.tournament_id
                      AND j.status = 'running'
                      AND j.lease_expires_at < NOW()
                """)
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT tournament_id, code_set, xgb_pin_os, state, eval_spec_json, data_hash
                    FROM arena_tournaments
                    WHERE state != 'done'
                    ORDER BY priority ASC, created_at ASC
                """)
                active = cur.fetchall()

            for t in active:
                tid = t["tournament_id"]
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT stage, status, COUNT(*)
                        FROM ft20_jobs WHERE tournament_id=%s
                        GROUP BY stage, status
                    """, (tid,))
                    counts = {}
                    for st, status, cnt in cur.fetchall():
                        counts.setdefault(st, {})[status] = cnt

                ext = counts.get("extract", {})
                ev = counts.get("eval", {})
                ext_total = sum(ext.values())
                ext_done = ext.get("done", 0)
                ev_total = sum(ev.values())
                ev_done = ev.get("done", 0)

                # Step 1: auto-enqueue eval only after the expected extract jobs and matching blobs exist
                if ev_total == 0 and t["eval_spec_json"]:
                    es = t["eval_spec_json"]
                    if isinstance(es, str):
                        es = json.loads(es)
                    expected_hash = t.get("data_hash")
                    if expected_hash:
                        reject_stale_extracts(conn, tid, expected_hash)
                    ready, _reason = extract_stage_ready(conn, tid, es, expected_hash)
                    if ready:
                        auto_enqueue_eval(conn, tid, es)
                        continue

                # Step 2: auto-aggregate when eval is 100% done (and extract is done)
                if ext_total > 0 and ext_done == ext_total and ev_total > 0 and ev_done == ev_total:
                    if t["code_set"] == "futures_top20":
                        auto_aggregate(conn, tid, t["code_set"], t["xgb_pin_os"])

        except Exception as e:
            print(f"[orch] error: {type(e).__name__}: {e}", flush=True)
            try:
                conn.close()
            except Exception:
                pass
            conn = None
            time.sleep(3.0)
            continue

        conn.commit()
        time.sleep(poll_sec)

    if conn:
        try:
            conn.close()
        except Exception:
            pass
    print("[orch] stopped cleanly", flush=True)


if __name__ == "__main__":
    run_orchestrator()
