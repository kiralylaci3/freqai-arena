#!/usr/bin/env python3
"""
Portable LAN Distributed FreqAI Arena Worker.
Connects to coordinator PostgreSQL (configured via arena_db.env),
atomically claims pending/stale jobs (FOR UPDATE SKIP LOCKED), runs Dual-Period OOS
evaluation across Period 1 (Sep 2025-Apr 2026) and Period 2 (May-Dec 2026),
and syncs results directly into PostgreSQL.
"""
import argparse
import json
import os
import pathlib
import platform
import socket
import sys
import threading
import time
import traceback

import psycopg2
import psycopg2.extras

from arena_strategies import PeriodMarketData, extract_strategy_dataset
from arena_models import evaluate_dual_period


def load_env_file(path: pathlib.Path) -> dict:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def connect_db(env: dict):
    hosts = [env.get("ARENA_DB_HOST", "127.0.0.1")]
    fb = env.get("ARENA_DB_HOST_FALLBACK", "")
    if fb and fb not in hosts:
        hosts.append(fb)
    last_err = None
    for h in hosts:
        try:
            conn = psycopg2.connect(
                host=h,
                port=int(env.get("ARENA_DB_PORT", "5432")),
                dbname=env.get("ARENA_DB_NAME", "freqai_arena"),
                user=env.get("ARENA_DB_USER", "arena_worker"),
                password=env["ARENA_DB_PASS"],
                connect_timeout=5,
            )
            return conn, h
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Could not connect to PostgreSQL on {hosts}: {last_err}")


class HeartbeatLoop(threading.Thread):
    def __init__(self, env: dict, worker_id: str, state: dict):
        super().__init__(daemon=True)
        self.env = env
        self.worker_id = worker_id
        self.state = state
        self.stop_ev = threading.Event()

    def run(self):
        while not self.stop_ev.wait(30.0):
            try:
                conn, _ = connect_db(self.env)
                with conn, conn.cursor() as cur:
                    job_id = self.state.get("current_job_id")
                    cur.execute(
                        "UPDATE workers SET status=%s, current_job_id=%s, last_heartbeat=NOW() WHERE worker_id=%s",
                        ("busy" if job_id else "idle", job_id, self.worker_id),
                    )
                    if job_id:
                        cur.execute("UPDATE jobs SET heartbeat_at=NOW() WHERE job_id=%s AND status='running'", (job_id,))
                conn.close()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=None, help="Path to arena_db.env")
    ap.add_argument("--p1-dir", default=None, help="Period 1 data dir (Sep 2025 - Apr 2026)")
    ap.add_argument("--p2-dir", default=None, help="Period 2 data dir (May - Dec 2026)")
    ap.add_argument("--max-jobs", type=int, default=0, help="Stop after N jobs (0 = run all / poll)")
    ap.add_argument("--poll", action="store_true", help="Keep polling every 30s when queue is empty")
    ap.add_argument("--n-jobs", type=int, default=max(1, min(4, (os.cpu_count() or 2) - 1)))
    args = ap.parse_args()

    here = pathlib.Path(__file__).resolve().parent
    env_path = pathlib.Path(args.env) if args.env else (here / "arena_db.env")
    if not env_path.exists():
        env_path = pathlib.Path.home() / ".config" / "freqai-secrets" / "arena_db.env"
    env = load_env_file(env_path)

    # Default data dirs relative to this script: its parent folder has data_period2 & data
    p1_dir = args.p1_dir or str(here.parent / "data_period2")
    p2_dir = args.p2_dir or str(here.parent / "data")

    hostname = socket.gethostname()
    os_info = f"{platform.system()} {platform.release()}"
    cpu_cores = os.cpu_count() or 2
    worker_id = f"{hostname}-{platform.system().lower()}"

    conn, connected_host = connect_db(env)
    with conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO workers (worker_id, hostname, os_info, cpu_cores, status, last_heartbeat)
            VALUES (%s, %s, %s, %s, 'online', NOW())
            ON CONFLICT (worker_id) DO UPDATE SET
                hostname=EXCLUDED.hostname,
                os_info=EXCLUDED.os_info,
                cpu_cores=EXCLUDED.cpu_cores,
                status='online',
                last_heartbeat=NOW()
            """,
            (worker_id, hostname, os_info, cpu_cores),
        )
    conn.close()
    print(f"[worker] Registered {worker_id} ({cpu_cores} cores, n_jobs={args.n_jobs}) -> PG {connected_host}", flush=True)

    # Preload both periods into memory once
    md_p1 = PeriodMarketData(p1_dir, "Period1 (Sep25-Apr26)")
    md_p2 = PeriodMarketData(p2_dir, "Period2 (May26-Dec26)")
    strat_cache = {}

    state = {"current_job_id": None}
    hb = HeartbeatLoop(env, worker_id, state)
    hb.start()

    done_count = 0
    try:
        while True:
            if args.max_jobs > 0 and done_count >= args.max_jobs:
                print(f"[worker] Reached --max-jobs={args.max_jobs}, exiting cleanly.", flush=True)
                break

            conn, _ = connect_db(env)
            job = None
            with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT job_id, tournament_id, strategy_id, model_id
                    FROM jobs
                    WHERE status = 'pending'
                       OR (status = 'running' AND COALESCE(heartbeat_at, claimed_at) < NOW() - INTERVAL '60 seconds')
                    ORDER BY priority DESC, job_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """
                )
                job = cur.fetchone()
                if job:
                    cur.execute(
                        """
                        UPDATE jobs
                        SET status = 'running',
                            worker_id = %s,
                            claimed_at = NOW(),
                            heartbeat_at = NOW(),
                            attempts = attempts + 1
                        WHERE job_id = %s
                        """,
                        (worker_id, job["job_id"]),
                    )
                    cur.execute(
                        "UPDATE workers SET status='busy', current_job_id=%s, last_heartbeat=NOW() WHERE worker_id=%s",
                        (job["job_id"], worker_id),
                    )
            conn.close()

            if not job:
                if args.poll:
                    time.sleep(30)
                    continue
                print("[worker] No pending jobs remaining, exiting.", flush=True)
                break

            jid = job["job_id"]
            sid = job["strategy_id"]
            mid = job["model_id"]
            tid = job["tournament_id"]
            state["current_job_id"] = jid
            t0 = time.time()
            print(f"[worker] Claimed job #{jid}: {sid} x {mid}", flush=True)

            try:
                if sid not in strat_cache:
                    df1 = extract_strategy_dataset(md_p1, sid)
                    df2 = extract_strategy_dataset(md_p2, sid)
                    strat_cache[sid] = (df1, df2)
                df1, df2 = strat_cache[sid]

                res = evaluate_dual_period(df1, df2, mid, n_jobs=args.n_jobs)
                p1, p2 = res["p1"], res["p2"]

                conn, _ = connect_db(env)
                with conn, conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO runs (
                            job_id, tournament_id, strategy_id, model_id, worker_id,
                            p1_signals, p1_trades, p1_wr, p1_cum_net, p1_pf, p1_max_dd, p1_auc,
                            p2_signals, p2_trades, p2_wr, p2_cum_net, p2_pf, p2_max_dd, p2_auc,
                            val_threshold, passed_dual_oos, score, details_json
                        ) VALUES (
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s
                        )
                        """,
                        (
                            jid, tid, sid, mid, worker_id,
                            p1["signals"], p1["trades"], p1["wr"], p1["cum_net"], p1["pf"], p1["max_dd"], p1["auc"],
                            p2["signals"], p2["trades"], p2["wr"], p2["cum_net"], p2["pf"], p2["max_dd"], p2["auc"],
                            res["val_threshold"], res["passed_dual_oos"], res["score"],
                            json.dumps({"elapsed_s": round(time.time() - t0, 2)}),
                        ),
                    )
                    cur.execute(
                        "UPDATE jobs SET status='done', finished_at=NOW(), error_msg=NULL WHERE job_id=%s",
                        (jid,),
                    )
                    cur.execute(
                        "UPDATE workers SET status='idle', current_job_id=NULL, jobs_completed=jobs_completed+1, last_heartbeat=NOW() WHERE worker_id=%s",
                        (worker_id,),
                    )
                conn.close()
                done_count += 1
                tag = "PASS" if res["passed_dual_oos"] else "----"
                print(
                    f"[worker] Done job #{jid} [{tag}] ({time.time() - t0:.1f}s): "
                    f"P1 {p1['cum_net']:+.2f}% PF={p1['pf']:.2f} ({p1['trades']}t) | "
                    f"P2 {p2['cum_net']:+.2f}% PF={p2['pf']:.2f} ({p2['trades']}t)",
                    flush=True,
                )
            except Exception as exc:
                err_txt = f"{type(exc).__name__}: {exc}"
                print(f"[worker] FAILED job #{jid}: {err_txt}", file=sys.stderr, flush=True)
                traceback.print_exc()
                try:
                    conn, _ = connect_db(env)
                    with conn, conn.cursor() as cur:
                        cur.execute(
                            "UPDATE jobs SET status='failed', finished_at=NOW(), error_msg=%s WHERE job_id=%s",
                            (err_txt[:500], jid),
                        )
                        cur.execute(
                            "UPDATE workers SET status='idle', current_job_id=NULL, last_heartbeat=NOW() WHERE worker_id=%s",
                            (worker_id,),
                        )
                    conn.close()
                except Exception:
                    pass
            finally:
                state["current_job_id"] = None
    finally:
        hb.stop_ev.set()


if __name__ == "__main__":
    main()
