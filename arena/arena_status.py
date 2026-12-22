#!/usr/bin/env python3
"""Human-readable CLI status for FreqAI Arena PostgreSQL tournament."""
import pathlib
import psycopg2
import psycopg2.extras

SECRETS_ENV = pathlib.Path.home() / ".config" / "freqai-secrets" / "arena_db.env"


def load_db_env():
    env = {}
    for line in SECRETS_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def main():
    env = load_db_env()
    conn = psycopg2.connect(
        host="127.0.0.1",
        port=int(env.get("ARENA_DB_PORT", "5432")),
        dbname=env.get("ARENA_DB_NAME", "freqai_arena"),
        user=env.get("ARENA_DB_USER", ""),
        password=env["ARENA_DB_PASS"],
        connect_timeout=5,
    )
    with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT (SELECT COUNT(*) FROM strategies) s, (SELECT COUNT(*) FROM models) m, (SELECT COUNT(*) FROM jobs) j, (SELECT COUNT(*) FROM runs) r")
        c = cur.fetchone()
        print(f"=== FREQAI ARENA STATUS ===")
        print(f"Strategies: {c['s']} | Models: {c['m']} | Jobs: {c['j']} | Runs: {c['r']}")

        cur.execute("SELECT status, COUNT(*) cnt FROM jobs GROUP BY status ORDER BY status")
        jc = {r["status"]: r["cnt"] for r in cur.fetchall()}
        print("Jobs by status:", jc)

        cur.execute("SELECT worker_id, hostname, status, cpu_cores, current_job_id, jobs_completed, last_heartbeat FROM workers ORDER BY last_heartbeat DESC")
        ws = cur.fetchall()
        print(f"\nWorkers ({len(ws)}):")
        for w in ws:
            print(f"  - {w['worker_id']} ({w['hostname']}, {w['cpu_cores']} cores) status={w['status']} job={w['current_job_id']} done={w['jobs_completed']} hb={w['last_heartbeat']}")

        cur.execute("SELECT strategy_id, model_id, p1_trades, p1_cum_net, p1_pf, p2_trades, p2_cum_net, p2_pf, passed_dual_oos, score FROM leaderboard LIMIT 10")
        rows = cur.fetchall()
        print(f"\nTop Leaderboard ({len(rows)} shown):")
        for r in rows:
            tag = "PASS" if r["passed_dual_oos"] else "----"
            print(
                f"  [{tag}] {r['strategy_id']:<26} {r['model_id']:<16} "
                f"P1: {r['p1_cum_net']:+6.2f}% (PF {r['p1_pf']:.2f}, {r['p1_trades']}t) | "
                f"P2: {r['p2_cum_net']:+6.2f}% (PF {r['p2_pf']:.2f}, {r['p2_trades']}t)"
            )


if __name__ == "__main__":
    main()
