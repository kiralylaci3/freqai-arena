#!/usr/bin/env python3
import argparse, json, socket
from pathlib import Path
import psycopg2, psycopg2.extras, requests

DIR = Path.home() / "freqtrade"

def get_conn():
    env = {}
    for line in (DIR / "pg_credentials.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return psycopg2.connect(
        host=env.get("PGHOST", "127.0.0.1"), port=int(env.get("PGPORT", "5432")),
        dbname=env.get("PGDATABASE", "freqai_hub"), user=env.get("PGUSER", "freqai"),
        password=env.get("PGPASSWORD", ""),
    )

def cmd_snapshot(_a):
    cfg_path = DIR / "user_data/config_arena_futures.json" if (DIR / "user_data/config_arena_futures.json").exists() else DIR / "user_data/config.json"
    cfg = json.loads(cfg_path.read_text())
    api = cfg["api_server"]
    base = f"http://127.0.0.1:{api.get('listen_port', 8080)}/api/v1"
    s = requests.Session()
    s.auth = (api.get("username", ""), api.get("password", ""))
    sc = s.get(f"{base}/show_config", timeout=10).json()
    bal = s.get(f"{base}/balance", timeout=10).json()
    prof = s.get(f"{base}/profit", timeout=10).json()
    st = s.get(f"{base}/status", timeout=10).json()
    stk = sc.get("stake_currency", "USDC")
    tot = free = float(bal.get("total", 0.0))
    for c in bal.get("currencies", []):
        if c.get("currency") == stk:
            tot, free = float(c.get("balance", 0.0)), float(c.get("free", 0.0))
            break
    w, l = int(prof.get("winning_trades", 0) or 0), int(prof.get("losing_trades", 0) or 0)
    wr = (w / (w + l) * 100.0) if (w + l) > 0 else None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO bot_snapshots (host_name, strategy_name, mode, total_balance_usdc,
               free_balance_usdc, open_trades, closed_profit_usdc, all_profit_usdc, winrate_pct)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (socket.gethostname(), sc.get("strategy", "unknown"),
             "dry_run" if sc.get("dry_run", True) else "live", tot, free,
             len(st) if isinstance(st, list) else 0,
             float(prof.get("profit_closed_coin", 0.0) or 0.0),
             float(prof.get("profit_all_coin", 0.0) or 0.0), wr),
        )
        print(f"snapshot_ok id={cur.fetchone()[0]} strat={sc.get('strategy')} tot={tot:.2f} free={free:.2f} open={len(st) if isinstance(st, list) else 0}")

def cmd_log_bt(a):
    d = json.loads(Path(a.json).read_text()) if a.json else {}
    g = lambda k, av, df=None: av if av is not None else d.get(k, df)
    pj = json.loads(a.params_json) if a.params_json else d.get("params_json")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO experiment_runs (host_name, strategy_name, strategy_version, freqai_model,
               timeframe, timerange, mode, trades_count, wins, losses, winrate_pct,
               profit_usdc, profit_pct, max_drawdown_pct, sharpe, params_json, notes)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (g("host_name", a.host_name, socket.gethostname()), g("strategy_name", a.strategy, "unknown"),
             g("strategy_version", a.version, "1.0"), g("freqai_model", a.model, "LightGBMRegressor"),
             g("timeframe", a.timeframe, "1h"), g("timerange", a.timerange), g("mode", a.mode, "backtest"),
             int(g("trades_count", a.trades, 0)), int(g("wins", a.wins, 0)), int(g("losses", a.losses, 0)),
             g("winrate_pct", a.winrate), g("profit_usdc", a.profit_usdc), g("profit_pct", a.profit_pct),
             g("max_drawdown_pct", a.max_dd), g("sharpe", a.sharpe),
             psycopg2.extras.Json(pj) if pj is not None else None, g("notes", a.notes)),
        )
        print(f"backtest_logged id={cur.fetchone()[0]} strat={g('strategy_name', a.strategy)} v={g('strategy_version', a.version)}")

def cmd_summary(_a):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM bot_snapshots"); sc = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM experiment_runs"); ec = cur.fetchone()[0]
        print(f"bot_snapshots={sc} experiment_runs={ec}")
        cur.execute("""SELECT id, to_char(created_at AT TIME ZONE 'Europe/Budapest','YYYY-MM-DD HH24:MI'),
            strategy_name, strategy_version, timeframe, timerange, trades_count, winrate_pct,
            profit_usdc, profit_pct, max_drawdown_pct, sharpe FROM experiment_runs ORDER BY id DESC LIMIT 10""")
        for r in cur.fetchall():
            print(" | ".join("-" if v is None else (f"{v:.2f}" if isinstance(v, float) else str(v)) for v in r))

p = argparse.ArgumentParser()
sub = p.add_subparsers(dest="cmd", required=True)
sub.add_parser("snapshot")
lb = sub.add_parser("log-backtest")
for f, t in [("--json", str), ("--host-name", str), ("--strategy", str), ("--version", str),
             ("--model", str), ("--timeframe", str), ("--timerange", str), ("--mode", str),
             ("--trades", int), ("--wins", int), ("--losses", int), ("--winrate", float),
             ("--profit-usdc", float), ("--profit-pct", float), ("--max-dd", float),
             ("--sharpe", float), ("--params-json", str), ("--notes", str)]:
    lb.add_argument(f, type=t)
sub.add_parser("summary")
args = p.parse_args()
{"snapshot": cmd_snapshot, "log-backtest": cmd_log_bt, "summary": cmd_summary}[args.cmd](args)
