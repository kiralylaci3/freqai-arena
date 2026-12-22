#!/usr/bin/env python3
"""Always-on FreqAI Arena SQL Coordinator (runs on Ubuntu server)."""
import json
import os
import pathlib
import signal
import sys
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

SECRETS_ENV = pathlib.Path.home() / ".config" / "freqai-secrets" / "arena_db.env"
ARENA_DIR = pathlib.Path.home() / "freqtrade" / "arena"
LEADERBOARD_PATH = ARENA_DIR / "leaderboard_latest.json"
WINNER_PATH = ARENA_DIR / "active_winner.json"

STOP = False


def handle_sig(signum, frame):
    global STOP
    STOP = True


signal.signal(signal.SIGTERM, handle_sig)
signal.signal(signal.SIGINT, handle_sig)


def load_db_env():
    env = {}
    for line in SECRETS_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def get_conn():
    env = load_db_env()
    return psycopg2.connect(
        host="127.0.0.1",
        port=int(env.get("ARENA_DB_PORT", "5432")),
        dbname=env.get("ARENA_DB_NAME", "freqai_arena"),
        user=env.get("ARENA_DB_USER", ""),
        password=env["ARENA_DB_PASS"],
        connect_timeout=5,
    )


def tick():
    ARENA_DIR.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # 1. Reclaim stale running jobs (>10 min without heartbeat)
            cur.execute(
                """
                UPDATE jobs
                SET status = 'pending',
                    worker_id = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    error_msg = COALESCE(error_msg, '') || ' [reclaimed stale lease]'
                WHERE status = 'running'
                  AND COALESCE(heartbeat_at, claimed_at) < NOW() - INTERVAL '60 seconds'
                RETURNING job_id, strategy_id, model_id
                """
            )
            reclaimed = cur.fetchall()
            if reclaimed:
                print(f"[coordinator] Reclaimed {len(reclaimed)} stale jobs: {[r['job_id'] for r in reclaimed]}", flush=True)

            # 2. Mark workers offline if no heartbeat for 5 minutes
            cur.execute(
                """
                UPDATE workers
                SET status = 'offline', current_job_id = NULL
                WHERE status != 'offline'
                  AND last_heartbeat < NOW() - INTERVAL '5 minutes'
                """
            )

            # 3. Collect summary snapshot
            cur.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status")
            job_counts = {r["status"]: int(r["cnt"]) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT worker_id, hostname, os_info, cpu_cores, status,
                       current_job_id, last_heartbeat, jobs_completed
                FROM workers
                ORDER BY last_heartbeat DESC
                """
            )
            workers = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT * FROM leaderboard LIMIT 25")
            top_rows = [dict(r) for r in cur.fetchall()]

            # 4. Promote top Dual-OOS winner if any passed
            winner = next((r for r in top_rows if r.get("passed_dual_oos")), None)
            if winner:
                winner_payload = {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "tournament_id": winner["tournament_id"],
                    "strategy_id": winner["strategy_id"],
                    "strategy_name": winner["strategy_name"],
                    "model_id": winner["model_id"],
                    "model_name": winner["model_name"],
                    "p1_cum_net": float(winner["p1_cum_net"]),
                    "p1_pf": float(winner["p1_pf"]),
                    "p2_cum_net": float(winner["p2_cum_net"]),
                    "p2_pf": float(winner["p2_pf"]),
                    "score": float(winner["score"] or 0.0),
                    "exit_mode": "stepped_tp",
                    "exit_mode_spec": "Mode C Stepped Dynamic Target Raise: init -1.3x/+2.6x ATR; +2.0x -> SL +1.0x / TP +4.0x; +3.5x -> SL +2.4x / TP +6.0x; 72h max hold",
                }
                WINNER_PATH.write_text(json.dumps(winner_payload, indent=2, default=str), encoding="utf-8")

            snapshot = {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "job_counts": job_counts,
                "workers": workers,
                "top_leaderboard": top_rows,
                "active_winner": winner["strategy_id"] + "+" + winner["model_id"] if winner else None,
            }
            LEADERBOARD_PATH.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
        conn.commit()


def main():
    print("[coordinator] Starting FreqAI Arena SQL Coordinator (60s loop)", flush=True)
    while not STOP:
        try:
            tick()
        except Exception as exc:
            print(f"[coordinator] tick error: {exc}", file=sys.stderr, flush=True)
        for _ in range(60):
            if STOP:
                break
            time.sleep(1)
    print("[coordinator] Stopped cleanly", flush=True)


if __name__ == "__main__":
    main()
