#!/usr/bin/env python3
"""
weekly_arena_retest.py — Automatic Weekly Arena Retest & Safe DEMO Bot Switcher.

Schedule: Every Sunday 23:00 Europe/Budapest via freqtrade-arena-weekly.timer (Persistent=true).
Runs OUR 12 strategies x 6 AI models x 3 exits (216 combos) through the distributed
PostgreSQL queue (arena_registry / arena_orchestrator / arena-worker + optional LAN helpers).
Uses rolling non-overlapping windows (~11m selection + most recent ~3m check) with strictly
purged walk-forward monthly folds (no leakage).
Automatically switches ONLY the DEMO bot (freqtrade-arena.service, port 8080) if and only if
the #1 selection-period challenger passes the strict check-period gate and health check;
rolls back automatically on any failure. NEVER touches live.
"""
import argparse
import concurrent.futures
import datetime
import fcntl
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import psycopg2.extras

BUDAPEST_TZ = ZoneInfo("Europe/Budapest")
ARENA_DIR = pathlib.Path.home() / "freqtrade" / "arena"
FT20_DIR = ARENA_DIR / "futures_top20"
DATA_DIR = FT20_DIR / "data"
OUT_DIR = ARENA_DIR / "results_auto"
OUT_DIR.mkdir(parents=True, exist_ok=True)
WINNER_PATH = ARENA_DIR / "active_winner_short.json"
LEGACY_WINNER_PATH = ARENA_DIR / "active_winner_futures.json"
STRAT_DIR = pathlib.Path.home() / "freqtrade" / "user_data" / "strategies"
if str(STRAT_DIR) not in sys.path:
    sys.path.insert(0, str(STRAT_DIR))
import split_system_common as _ssc
import weekly_arena_long
PARITY_PATH = OUT_DIR / "parity_report.json"
LOCK_PATH = pathlib.Path("/tmp/weekly_arena_retest.lock")
VENV_PY = pathlib.Path.home() / "freqtrade" / ".venv" / "bin" / "python"

for p in (str(ARENA_DIR), str(FT20_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from arena_registry import load_db_env, connect_db
import ft20_core as ft20
import train_ft20_winner as trainer
import switch_demo_winner as switcher

MIN_FREE_DISK_BYTES = 5 * 1024 ** 3  # 5 GiB
SEL_DAYS = 330   # ~11 months rolling selection window
CHECK_DAYS = 90  # ~3 months rolling check (held-out) window
MIN_SEL_TRADES = 30
MIN_CHECK_TRADES = 15
KEEP_WEEKLY_BLOBS = 3


def now_bp() -> str:
    return datetime.datetime.now(BUDAPEST_TZ).isoformat()


def ms_to_bp(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000.0, tz=BUDAPEST_TZ).isoformat()


def atomic_write_json(path: pathlib.Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp_{os.getpid()}_{path.name}"
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def fetch_json_retry(url: str, retries: int = 4, timeout: int = 25):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt == retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise last_err


def wait_for_monthly_retrain(max_wait_sec: int = 3600) -> None:
    """Avoid overlapping with freqtrade-ft20-retrain.service."""
    waited = 0
    while waited < max_wait_sec:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", "freqtrade-ft20-retrain.service"],
            capture_output=True, text=True, timeout=5,
        )
        if r.stdout.strip() != "active":
            return
        print(f"[weekly] freqtrade-ft20-retrain.service active, waiting 30s ({waited}s/{max_wait_sec}s)...", flush=True)
        time.sleep(30)
        waited += 30
    raise RuntimeError("Timed out waiting for freqtrade-ft20-retrain.service to finish")


def compute_last_closed_hour_ms() -> int:
    """Return UTC epoch ms of the start of the current hour (so open_time < end_ms are 100% closed 1h bars)."""
    rem = int(time.time()) % 3600
    if rem < 5:
        time.sleep(5 - rem)
    return (int(time.time()) // 3600) * 3600 * 1000


def refresh_symbol_atomic(sym: str, end_ms: int) -> dict:
    """Incrementally fetch closed 1m klines & funding rates up to end_ms and write atomically."""
    out_k = DATA_DIR / f"{sym}_1m.npz"
    out_f = DATA_DIR / f"{sym}_funding.npz"
    if not out_k.exists() or not out_f.exists():
        raise FileNotFoundError(f"Base data missing for {sym} in {DATA_DIR}")

    now_ms = int(time.time() * 1000)
    safe_end_ms = min(end_ms, (now_ms // 60_000) * 60_000)

    k = np.load(out_k)
    ot0 = k["open_time"]
    last_ot = int(ot0[-1]) if len(ot0) else 0
    new_k = []
    cur = last_ot + 60_000
    while cur < safe_end_ms:
        qs = urllib.parse.urlencode({
            "symbol": sym, "interval": "1m",
            "startTime": cur, "endTime": safe_end_ms - 1, "limit": 1500,
        })
        batch = fetch_json_retry(f"https://fapi.binance.com/fapi/v1/klines?{qs}")
        if not batch:
            break
        for row in batch:
            rot = int(row[0])
            rct = int(row[6])
            if rot < safe_end_ms and rct < safe_end_ms and rct < now_ms:
                new_k.append((
                    rot, rct, float(row[1]), float(row[2]),
                    float(row[3]), float(row[4]), float(row[5]), float(row[7]),
                ))
        nxt = int(batch[-1][0]) + 60_000
        if nxt <= cur or len(batch) < 1500:
            break
        cur = nxt

    if new_k:
        arr = np.array(new_k, dtype=np.float64)
        ot_all = np.concatenate([k["open_time"], arr[:, 0].astype(np.int64)])
        ct_all = np.concatenate([k["close_time"], arr[:, 1].astype(np.int64)])
        o_all = np.concatenate([k["open"], arr[:, 2].astype(np.float32)])
        h_all = np.concatenate([k["high"], arr[:, 3].astype(np.float32)])
        l_all = np.concatenate([k["low"], arr[:, 4].astype(np.float32)])
        c_all = np.concatenate([k["close"], arr[:, 5].astype(np.float32)])
        v_all = np.concatenate([k["volume"], arr[:, 6].astype(np.float32)])
        qv_all = np.concatenate([k["quote_volume"], arr[:, 7].astype(np.float32)])
        keep = (ot_all < safe_end_ms) & (ct_all < safe_end_ms)
        ot_all, ct_all = ot_all[keep], ct_all[keep]
        o_all, h_all, l_all, c_all, v_all, qv_all = (
            o_all[keep], h_all[keep], l_all[keep], c_all[keep], v_all[keep], qv_all[keep]
        )
        _, uidx = np.unique(ot_all, return_index=True)
        tmp_k = DATA_DIR / f".tmp_{os.getpid()}_{sym}_1m.npz"
        np.savez(
            tmp_k,
            open_time=ot_all[uidx], close_time=ct_all[uidx],
            open=o_all[uidx], high=h_all[uidx], low=l_all[uidx],
            close=c_all[uidx], volume=v_all[uidx], quote_volume=qv_all[uidx],
        )
        os.replace(tmp_k, out_k)
        final_last_ot = int(ot_all[uidx][-1])
    else:
        final_last_ot = last_ot

    f = np.load(out_f)
    ft0 = f["funding_time"]
    last_ft = int(ft0[-1]) if len(ft0) else 0
    new_f = []
    fcur = last_ft + 1
    while fcur <= safe_end_ms:
        qs = urllib.parse.urlencode({
            "symbol": sym, "startTime": fcur, "endTime": safe_end_ms, "limit": 1000,
        })
        batch = fetch_json_retry(f"https://fapi.binance.com/fapi/v1/fundingRate?{qs}")
        if not batch:
            break
        for item in batch:
            tms = int(item["fundingTime"])
            if tms <= safe_end_ms:
                new_f.append((tms, float(item["fundingRate"])))
        nxt = int(batch[-1]["fundingTime"]) + 1
        if nxt <= fcur or len(batch) < 1000:
            break
        fcur = nxt

    if new_f:
        farr = np.array(new_f, dtype=np.float64)
        ft_all = np.concatenate([f["funding_time"], farr[:, 0].astype(np.int64)])
        fr_all = np.concatenate([f["funding_rate"], farr[:, 1].astype(np.float64)])
        _, uidx = np.unique(ft_all, return_index=True)
        tmp_f = DATA_DIR / f".tmp_{os.getpid()}_{sym}_funding.npz"
        np.savez(tmp_f, funding_time=ft_all[uidx], funding_rate=fr_all[uidx])
        os.replace(tmp_f, out_f)

    return {"symbol": sym, "added_1m": len(new_k), "added_funding": len(new_f), "last_open_ms": final_last_ot}


def refresh_all_data_and_features() -> tuple[int, dict]:
    t0 = time.time()
    end_ms = compute_last_closed_hour_ms()
    infos = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(refresh_symbol_atomic, s, end_ms) for s in ft20.SYMBOLS]
        for fut in futs:
            infos.append(fut.result())

    sym_paths = {s: (DATA_DIR / f"{s}_1m.npz", DATA_DIR / f"{s}_funding.npz") for s in ft20.SYMBOLS}
    sym_frames = trainer.build_features_from_dirs(sym_paths)
    feat_all = pd.concat(list(sym_frames.values()), ignore_index=True)
    tmp_feat = DATA_DIR / f".tmp_{os.getpid()}_features_1h.parquet"
    feat_all.to_parquet(tmp_feat, index=False)
    os.replace(tmp_feat, DATA_DIR / "features_1h.parquet")

    actual_end_ms = min(int(df["close_time"].max()) + 1 for df in sym_frames.values())
    total_added = sum(x["added_1m"] for x in infos)
    print(f"[weekly] Data refreshed in {time.time() - t0:.1f}s | +{total_added} 1m bars | end={ms_to_bp(actual_end_ms)}", flush=True)
    return actual_end_ms, {
        "refresh_sec": round(time.time() - t0, 1),
        "added_1m_bars_total": total_added,
        "data_end_ms": actual_end_ms,
        "data_end_budapest": ms_to_bp(actual_end_ms),
    }


def run_server_extract_stage(conn, tid: str, strategies: list[str], symbols: list[str]) -> None:
    """
    Execute extract stage on the server using freshly refreshed DATA_DIR and store
    job rows in ft20_jobs + parquet blobs in ft20_extract_blobs.
    Running extract on the server prevents stale local data on remote Windows workers
    from corrupting a freshly refreshed weekly run, while all eval jobs (95% of compute)
    run distributed across coordinator-w1 + remote workers reading blobs from PostgreSQL.
    """
    feat_all = pd.read_parquet(DATA_DIR / "features_1h.parquet")
    feat_by_sym = {
        s: g.sort_values("close_time").reset_index(drop=True)
        for s, g in feat_all.groupby("symbol")
    }
    done = 0
    total = len(strategies) * len(symbols)
    t0 = time.time()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    pre_rows = [
        (tid, f"extract__{sid}__{sym}", "extract", json.dumps({"strategy_id": sid, "symbol": sym}), "running", "ubuntu-server-weekly", 1, now_utc, now_utc + datetime.timedelta(seconds=900))
        for sid in strategies for sym in symbols
    ]
    with conn, conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO ft20_jobs (tournament_id, job_id, stage, payload_json, status, worker_id, attempt, started_at, lease_expires_at) VALUES %s ON CONFLICT (tournament_id, job_id) DO NOTHING",
            pre_rows,
            page_size=250,
        )
    print(f"[weekly] Pre-registered {len(pre_rows)} extract jobs for {tid}", flush=True)
    for sid in strategies:
        for sym in symbols:
            jid = f"extract__{sid}__{sym}"
            payload = json.dumps({"strategy_id": sid, "symbol": sym})
            jt0 = time.time()
            with conn, conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO ft20_jobs (tournament_id, job_id, stage, payload_json, status, worker_id, attempt, started_at, lease_expires_at)
                    VALUES (%s, %s, 'extract', %s, 'running', 'ubuntu-server-weekly', 1, NOW(), NOW() + INTERVAL '60 seconds')
                    ON CONFLICT (tournament_id, job_id) DO NOTHING
                """, (tid, jid, payload))
            df = ft20.extract_pair_strategy(sym, sid, feat_by_sym[sym], str(DATA_DIR))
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
            rhash = ft20.canonical_hash(sig)
            dur_ms = int((time.time() - jt0) * 1000)
            with conn, conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO ft20_extract_blobs (tournament_id, strategy_id, symbol, row_count, result_hash, parquet_bytes)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tournament_id, strategy_id, symbol)
                    DO UPDATE SET row_count=EXCLUDED.row_count, result_hash=EXCLUDED.result_hash, parquet_bytes=EXCLUDED.parquet_bytes
                """, (tid, sid, sym, len(df), rhash, psycopg2.Binary(pbytes)))
                cur.execute("""
                    UPDATE ft20_jobs
                    SET status='done', finished_at=NOW(), lease_expires_at=NULL,
                        duration_ms=%s, result_hash=%s, result_json=%s
                    WHERE tournament_id=%s AND job_id=%s
                """, (dur_ms, rhash, json.dumps(sig), tid, jid))
            done += 1
    print(f"[weekly] Server extract done: {done}/{total} jobs in {time.time() - t0:.1f}s", flush=True)


def wait_for_tournament_done(conn, tid: str, timeout_sec: int = 21600) -> dict:
    """Wait for arena-orchestrator to enqueue eval, workers to finish, and state='done'."""
    t0 = time.time()
    last_log = 0.0
    while (time.time() - t0) < timeout_sec:
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT state, result_path FROM arena_tournaments WHERE tournament_id=%s", (tid,))
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"Tournament {tid} vanished from arena_tournaments")
            state, res_path = row

            cur.execute("""
                SELECT stage, status, COUNT(*)
                FROM ft20_jobs WHERE tournament_id=%s
                GROUP BY stage, status
            """, (tid,))
            counts = {}
            for st, status, cnt in cur.fetchall():
                counts.setdefault(st, {})[status] = int(cnt)

        failed = sum(v.get("failed", 0) for v in counts.values())
        if failed > 0:
            raise RuntimeError(f"Tournament {tid} has {failed} permanently failed jobs: {counts}")

        if state == "done":
            return {"state": state, "result_path": res_path, "counts": counts}

        if (time.time() - last_log) >= 30.0:
            print(f"[weekly] Waiting for {tid} | state={state} | counts={counts}", flush=True)
            last_log = time.time()
        time.sleep(4.0)

    raise TimeoutError(f"Tournament {tid} did not complete within {timeout_sec}s")


def load_ineligible_combos() -> set[str]:
    if not PARITY_PATH.exists():
        return set()
    try:
        rep = json.loads(PARITY_PATH.read_text(encoding="utf-8"))
        return set(rep.get("ineligible_combos", []))
    except Exception:
        return set()


def load_fapi_exchange_filters(symbols: list[str]) -> dict:
    """Fetch live Binance USDC-M Futures lot-size & minNotional filters, with safe BTC/ETH fallbacks."""
    out = {k: dict(v) for k, v in ft20.DEFAULT_CRITICAL_EXCHANGE_FILTERS.items()}
    try:
        info = fetch_json_retry("https://fapi.binance.com/fapi/v1/exchangeInfo", retries=3, timeout=20)
        sym_set = set(symbols)
        for s in info.get("symbols", []):
            sym = s.get("symbol")
            if sym not in sym_set:
                continue
            flts = {f["filterType"]: f for f in s.get("filters", [])}
            lot = flts.get("LOT_SIZE", {})
            mn = flts.get("MIN_NOTIONAL", {})
            out[sym] = {
                "stepSize": float(lot.get("stepSize", 0.0)),
                "minQty": float(lot.get("minQty", 0.0)),
                "minNotional": float(mn.get("notional", 5.0)),
            }
    except Exception as e:
        print(f"[weekly] WARN: exchangeInfo fetch failed ({type(e).__name__}: {e}); using critical fallbacks", flush=True)
    return out


def evaluate_rolling_and_compare(
    conn,
    tid: str,
    data_end_ms: int,
    active_winner: dict,
    ineligible: set[str],
    initial_selection: bool = False,
) -> dict:
    """
    Evaluate all completed combos on rolling non-overlapping windows:
      - selection: [sel_start_ms, sel_end_ms) (~11m)
      - check:     [check_start_ms, data_end_ms) (~3m)
    Strictly select threshold and challenger rank on selection period ONLY.
    Check period is pass/fail ONLY for the #1 selection challenger.
    """
    check_end_ms = data_end_ms
    check_start_ms = data_end_ms - CHECK_DAYS * 86400 * 1000
    sel_end_ms = check_start_ms
    sel_start_ms = max(ft20.VAL_START_MS, check_start_ms - SEL_DAYS * 86400 * 1000)
    f30_ms = data_end_ms - 30 * 86400 * 1000
    f14_ms = data_end_ms - 14 * 86400 * 1000
    f7_ms = data_end_ms - 7 * 86400 * 1000

    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT stage, worker_id, COUNT(*) AS jobs_done,
                   COUNT(*) FILTER (WHERE attempt > 1) AS retried_jobs,
                   SUM(duration_ms) AS busy_ms
            FROM ft20_jobs WHERE tournament_id=%s AND status='done'
            GROUP BY stage, worker_id ORDER BY stage, worker_id
        """, (tid,))
        w_rows = [dict(r) for r in cur.fetchall()]

        cur.execute("""
            SELECT job_id, stage, status, attempt, worker_id, error_msg
            FROM ft20_jobs WHERE tournament_id=%s AND (status != 'done' OR attempt > 1)
            ORDER BY job_id LIMIT 50
        """, (tid,))
        fail_rows = [dict(r) for r in cur.fetchall()]

        cur.execute("""
            SELECT payload_json, result_json
            FROM ft20_jobs WHERE tournament_id=%s AND stage='eval' AND status='done'
        """, (tid,))
        eval_rows = cur.fetchall()

    # Aggregate jobs per machine
    jobs_per_machine: dict[str, dict] = {}
    for r in w_rows:
        wid = str(r["worker_id"] or "unknown")
        machine = "ubuntu-server" if wid.startswith("ubuntu-server") else ("remote-worker" if wid.startswith("worker-") else wid)
        m_entry = jobs_per_machine.setdefault(machine, {"extract": 0, "eval": 0, "total": 0, "busy_sec": 0.0, "workers": {}})
        cnt = int(r["jobs_done"])
        st = str(r["stage"])
        bsec = round(float(r["busy_ms"] or 0) / 1000.0, 1)
        m_entry[st] = m_entry.get(st, 0) + cnt
        m_entry["total"] += cnt
        m_entry["busy_sec"] = round(m_entry["busy_sec"] + bsec, 1)
        w_e = m_entry["workers"].setdefault(wid, {"extract": 0, "eval": 0, "busy_sec": 0.0})
        w_e[st] = w_e.get(st, 0) + cnt
        w_e["busy_sec"] = round(w_e["busy_sec"] + bsec, 1)

    combos: dict[tuple[str, str, str], list] = {}
    sids_needed = set()
    for r in eval_rows:
        p = json.loads(r["payload_json"])
        res = json.loads(r["result_json"])
        key = (p["strategy_id"], p["model_id"], p["exit_mode"])
        sids_needed.add(p["strategy_id"])
        combos.setdefault(key, []).append((p["fold_id"], res))

    strat_dfs: dict[str, pd.DataFrame] = {}
    with conn.cursor() as cur:
        for sid in sorted(sids_needed):
            cur.execute("""
                SELECT symbol, parquet_bytes FROM ft20_extract_blobs
                WHERE tournament_id=%s AND strategy_id=%s ORDER BY symbol
            """, (tid, sid))
            parts = [pd.read_parquet(io.BytesIO(bytes(b))) for _, b in cur.fetchall()]
            if parts:
                _df_s = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
                # Build strictly causal sideways-ok lookup once from 1h features (BTC ADX14 >= 20 OR coin ADX14 >= 25)
                if "_sw_lookup" not in locals():
                    _f1h = pd.read_parquet(DATA_DIR / "features_1h.parquet", columns=["symbol", "close_time", "high", "low", "close"])
                    _btc = _f1h[_f1h["symbol"] == "BTCUSDC"].sort_values("close_time")
                    _btc_adx = pd.Series(
                        np.nan_to_num(_ssc.compute_adx14(_btc["high"].values, _btc["low"].values, _btc["close"].values, 14), nan=0.0),
                        index=_btc["close_time"].values.astype(np.int64),
                    )
                    _sw_parts = []
                    for _sym, _grp in _f1h.groupby("symbol", sort=False):
                        _g = _grp.sort_values("close_time")
                        _cadx = np.nan_to_num(_ssc.compute_adx14(_g["high"].values, _g["low"].values, _g["close"].values, 14), nan=0.0)
                        _badx = _btc_adx.reindex(_g["close_time"].values.astype(np.int64)).fillna(0.0).values
                        _sw_parts.append(pd.DataFrame({
                            "symbol": _sym,
                            "entry_time_ms": _g["close_time"].values.astype(np.int64),
                            "sideways_ok": _ssc.sideways_ok(_badx, _cadx, _ssc.DEFAULT_SIDEWAYS_CFG),
                        }))
                    _sw_lookup = pd.concat(_sw_parts, ignore_index=True)
                _df_s = _df_s.merge(_sw_lookup, on=["symbol", "entry_time_ms"], how="left")
                _df_s["sideways_ok"] = _df_s["sideways_ok"].fillna(True).astype(bool)
                # SHORT competition: strictly short signals (direction == -1) & non-sideways market
                strat_dfs[sid] = _df_s

    exchange_filters = load_fapi_exchange_filters(list(ft20.SYMBOLS))
    cur_sid = str(active_winner.get("strategy_id", "s03_ema_trend_pullback"))
    cur_mid = str(active_winner.get("model_id", "catboost"))
    cur_em = str(active_winner.get("exit_mode", "be_trail"))
    cur_thr = float(active_winner.get("val_thr", 0.60))

    records = []
    cur_winner_eval = None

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
                ia = np.array(idxs, dtype=int)
                valid = ia < len(df)
                ia = ia[valid]
                pa = np.array(ps, dtype=float)[valid]
                probs[ia] = pa
                has_pred[ia] = True

        short_sw = (df["direction"].to_numpy() == -1) & df["sideways_ok"].to_numpy(dtype=bool)
        sel_mask = has_pred & short_sw & (tin >= sel_start_ms) & (tin < sel_end_ms)
        chk_mask = has_pred & short_sw & (tin >= check_start_ms) & (tin < check_end_ms)
        ex_col, ret_col, fun_col = f"exit_time_{emode}", f"net_{emode}", f"fund_{emode}"

        # Selection strictly on selection window ONLY
        best_thr = 0.45
        best_score = -1e9
        best_sel = None
        fallback_sel = None
        for thr in ft20.THR_GRID:
            vm = ft20.simulate_portfolio(df[sel_mask & (probs >= thr)], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
            if thr == 0.45:
                fallback_sel = vm
            if vm["trades"] >= MIN_SEL_TRADES:
                sc = ft20.val_score(vm)
                if sc > best_score:
                    best_score = sc
                    best_thr = thr
                    best_sel = vm
        if best_sel is None:
            best_thr = 0.45
            best_sel = fallback_sel
            best_score = ft20.val_score(best_sel)

        chk_m = ft20.simulate_portfolio(df[chk_mask & (probs >= best_thr)], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
        combo_key = f"{sid}__{mid}__{emode}"
        rec = {
            "strategy_id": sid,
            "strategy_name": ft20.STRAT_NAME.get(sid, sid),
            "model_id": mid,
            "model_name": ft20.MODEL_NAME.get(mid, mid),
            "exit_mode": emode,
            "val_thr": best_thr,
            "val_score": round(float(best_score), 4),
            "eligible": combo_key not in ineligible,
            "selection": best_sel,
            "check": chk_m,
        }
        records.append(rec)

        if (sid, mid, emode) == (cur_sid, cur_mid, cur_em):
            # Evaluate current winner at its ACTIVE threshold on rolling selection, check, and 30/14/7d
            p_ok = has_pred & (probs >= cur_thr)
            cur_sel = ft20.simulate_portfolio(df[sel_mask & p_ok], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
            cur_chk = ft20.simulate_portfolio(df[chk_mask & p_ok], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
            cur_30d = ft20.simulate_portfolio(df[(tin >= f30_ms) & (tin < data_end_ms) & p_ok], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
            cur_14d = ft20.simulate_portfolio(df[(tin >= f14_ms) & (tin < data_end_ms) & p_ok], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
            cur_7d = ft20.simulate_portfolio(df[(tin >= f7_ms) & (tin < data_end_ms) & p_ok], ex_col, ret_col, fun_col, start_equity=1000.0, exchange_filters=exchange_filters)
            cur_winner_eval = {
                "strategy_id": cur_sid,
                "strategy_name": ft20.STRAT_NAME.get(cur_sid, cur_sid),
                "model_id": cur_mid,
                "model_name": ft20.MODEL_NAME.get(cur_mid, cur_mid),
                "exit_mode": cur_em,
                "active_thr": cur_thr,
                "reselected_val_thr": best_thr,
                "val_score_at_active_thr": round(float(ft20.val_score(cur_sel)), 4),
                "selection": cur_sel,
                "check_holdout": cur_chk,
                "last_30d": cur_30d,
                "last_14d": cur_14d,
                "last_7d": cur_7d,
            }

    # Rank strictly by selection-period score
    records.sort(key=lambda r: (r["val_score"], r["selection"]["cum_net"]), reverse=True)
    for idx, r in enumerate(records, 1):
        r["selection_rank"] = idx
        if cur_winner_eval and (r["strategy_id"], r["model_id"], r["exit_mode"]) == (cur_sid, cur_mid, cur_em):
            cur_winner_eval["selection_rank"] = idx

    # Strict no-cherry-picking challenger rule:
    # Pick ONLY the #1 eligible combo by selection-period score, then check pass/fail on check period!
    eligible_recs = [r for r in records if r["eligible"]]
    top_sel = eligible_recs[0] if eligible_recs else None

    verdict = "keep"
    challenger_report = None
    if initial_selection:
        qualifying = [
            r for r in eligible_recs
            if r["selection"]["trades"] >= MIN_SEL_TRADES
            and r["check"]["trades"] >= MIN_CHECK_TRADES
            and float(r["selection"]["cum_net"]) > 0.0
            and float(r["check"]["cum_net"]) > 0.0
        ]
        if qualifying:
            best_init = qualifying[0]
            verdict = "initial_winner"
            challenger_report = {
                **best_init,
                "qualifies": True,
                "qualifying_count": len(qualifying),
                "gate_reasons": ["initial_selection_highest_score_profitable_both_periods"],
                "min_trades_rule": {"selection_min": MIN_SEL_TRADES, "check_min": MIN_CHECK_TRADES},
            }
        else:
            verdict = "no_qualifier"
            challenger_report = {
                "qualifies": False,
                "qualifying_count": 0,
                "gate_reasons": ["no_candidate_profitable_in_both_periods_with_min_trades"],
                "min_trades_rule": {"selection_min": MIN_SEL_TRADES, "check_min": MIN_CHECK_TRADES},
            }
    elif top_sel and cur_winner_eval:
        same_as_current = (
            top_sel["strategy_id"] == cur_sid
            and top_sel["model_id"] == cur_mid
            and top_sel["exit_mode"] == cur_em
            and abs(float(top_sel["val_thr"]) - cur_thr) < 1e-9
        )
        reasons = []
        if same_as_current:
            reasons.append("current_winner_is_already_rank_1_on_selection")
        else:
            if top_sel["selection"]["trades"] < MIN_SEL_TRADES:
                reasons.append(f"selection_trades_below_min ({top_sel['selection']['trades']} < {MIN_SEL_TRADES})")
            if top_sel["check"]["trades"] < MIN_CHECK_TRADES:
                reasons.append(f"check_trades_below_min ({top_sel['check']['trades']} < {MIN_CHECK_TRADES})")
            if top_sel["selection"]["cum_net"] <= cur_winner_eval["selection"]["cum_net"]:
                reasons.append(f"selection_net_not_higher ({top_sel['selection']['cum_net']} <= {cur_winner_eval['selection']['cum_net']})")
            if top_sel["check"]["cum_net"] <= cur_winner_eval["check_holdout"]["cum_net"]:
                reasons.append(f"check_net_not_higher ({top_sel['check']['cum_net']} <= {cur_winner_eval['check_holdout']['cum_net']})")
            if top_sel["selection"]["max_dd"] > cur_winner_eval["selection"]["max_dd"]:
                reasons.append(f"selection_dd_worse ({top_sel['selection']['max_dd']} > {cur_winner_eval['selection']['max_dd']})")
            if top_sel["check"]["max_dd"] > cur_winner_eval["check_holdout"]["max_dd"]:
                reasons.append(f"check_dd_worse ({top_sel['check']['max_dd']} > {cur_winner_eval['check_holdout']['max_dd']})")

        qualifies = (not same_as_current) and (len(reasons) == 0)
        if qualifies:
            verdict = "challenger_better"
        challenger_report = {
            **top_sel,
            "qualifies": qualifies,
            "gate_reasons": reasons if reasons else ["passed_all_selection_and_check_gates"],
            "min_trades_rule": {"selection_min": MIN_SEL_TRADES, "check_min": MIN_CHECK_TRADES},
        }

    # Sanity gate: fail tournament if any strategy has 0 trades across all combos or incomplete fold coverage
    strat_max_sel_tr = {}
    strat_max_chk_tr = {}
    for r in records:
        s_id = r["strategy_id"]
        strat_max_sel_tr[s_id] = max(strat_max_sel_tr.get(s_id, 0), int(r["selection"]["trades"]))
        strat_max_chk_tr[s_id] = max(strat_max_chk_tr.get(s_id, 0), int(r["check"]["trades"]))
    zero_sel = [k for k, v in strat_max_sel_tr.items() if v == 0]
    zero_chk = [k for k, v in strat_max_chk_tr.items() if v == 0]
    if zero_sel or zero_chk:
        raise RuntimeError(f"Sanity gate failed: strategies with 0 trades across all combos: sel={zero_sel}, chk={zero_chk}")
    if len(records) < len(strat_dfs) * 18 and len(strat_dfs) >= 12:
        raise RuntimeError(f"Sanity gate failed: incomplete combo count {len(records)} < {len(strat_dfs) * 18}")

    return {
        "windows": {
            "selection_start_budapest": ms_to_bp(sel_start_ms),
            "selection_end_budapest": ms_to_bp(sel_end_ms),
            "check_start_budapest": ms_to_bp(check_start_ms),
            "check_end_budapest": ms_to_bp(check_end_ms),
            "selection_days": round((sel_end_ms - sel_start_ms) / 86400_000.0, 1),
            "check_days": CHECK_DAYS,
        },
        "jobs_per_machine": jobs_per_machine,
        "failures": fail_rows,
        "current_winner": cur_winner_eval,
        "top5": records[:5],
        "best_challenger": challenger_report,
        "verdict": verdict,
        "combos_evaluated": len(records),
    }


def cleanup_old_weekly_intermediates(conn) -> dict:
    """Keep all weekly_YYYYMMDD.json summaries and futures_top20_v1, prune old weekly DB blobs/jobs > KEEP_WEEKLY_BLOBS."""
    pruned = []
    with conn, conn.cursor() as cur:
        cur.execute("""
            SELECT tournament_id FROM arena_tournaments
            WHERE tournament_id LIKE 'weekly_20%' AND state = 'done'
            ORDER BY created_at DESC
        """)
        tids = [r[0] for r in cur.fetchall()]
        for old_tid in tids[KEEP_WEEKLY_BLOBS:]:
            cur.execute("DELETE FROM ft20_extract_blobs WHERE tournament_id=%s", (old_tid,))
            cur.execute("DELETE FROM ft20_jobs WHERE tournament_id=%s", (old_tid,))
            pruned.append(old_tid)
    return {"pruned_weekly_tournaments": pruned, "kept_recent": KEEP_WEEKLY_BLOBS}


def main():
    ap = argparse.ArgumentParser(description="Automatic Weekly Arena Retest & Safe DEMO Bot Switcher")
    ap.add_argument("--smoke", action="store_true", help="Small quick proof run (2 strats x 2 models x 1 exit x 2 folds), separate smoke summary, never touches weekly_latest.json or demo bot")
    ap.add_argument("--skip-refresh", action="store_true", help="Skip Binance data refresh (use existing DATA_DIR)")
    ap.add_argument("--simulate-failure", action="store_true", help="Test failure handling: write status=failed and exit non-zero")
    ap.add_argument("--no-auto-switch", action="store_true", help="Evaluate and report only without switching demo bot")
    ap.add_argument("--dry-run", action="store_true", help="Verify split SHORT/LONG wiring & run dry-run LONG check without touching live bots")
    ap.add_argument("--initial-selection", action="store_true", help="Initial selection without incumbent preference")
    args = ap.parse_args()
    if args.dry_run:
        sw_ok = WINNER_PATH.exists() or LEGACY_WINNER_PATH.exists()
        lw_ok = weekly_arena_long.LONG_WINNER_PATH.exists()
        lres = weekly_arena_long.run_long_arena("dry_run_check", smoke=True, no_auto_switch=True)
        print(json.dumps({"dry_run": True, "short_winner_exists": sw_ok, "long_winner_exists": lw_ok, "long_arena_status": lres.get("status"), "long_verdict": lres.get("verdict")}, indent=2))
        return

    try:
        os.nice(15)
    except Exception:
        pass

    started_bp = now_bp()
    today_tag = datetime.datetime.now(BUDAPEST_TZ).strftime("%Y%m%d")
    ts_tag = datetime.datetime.now(BUDAPEST_TZ).strftime("%Y%m%d_%H%M%S")
    tid = f"weekly_smoke_{ts_tag}" if args.smoke else f"weekly_{today_tag}"

    dated_summary = OUT_DIR / (f"{tid}.json" if args.smoke else f"weekly_{today_tag}.json")
    latest_summary = None if args.smoke else (OUT_DIR / "weekly_latest.json")

    def write_summary(obj: dict):
        atomic_write_json(dated_summary, obj)
        if latest_summary is not None:
            atomic_write_json(latest_summary, obj)

    active_winner = json.loads(WINNER_PATH.read_text(encoding="utf-8")) if WINNER_PATH.exists() else (json.loads(LEGACY_WINNER_PATH.read_text(encoding="utf-8")) if LEGACY_WINNER_PATH.exists() else {})

    base_summary = {
        "status": "running",
        "reason": None,
        "tournament_id": tid,
        "smoke": bool(args.smoke),
        "started_at_budapest": started_bp,
        "ended_at_budapest": None,
        "data_end_budapest": None,
        "windows": None,
        "jobs_per_machine": {},
        "failures": [],
        "current_winner": None,
        "top5": [],
        "best_challenger": None,
        "verdict": "keep",
        "previous_winner": active_winner,
        "new_winner": active_winner,
        "switched": False,
        "switch_reason": "pending",
        "switch_time_budapest": None,
        "rollback": {"triggered": False, "restored_ok": None, "reason": None},
        "ineligible_combos": sorted(load_ineligible_combos()),
    }

    # Acquire exclusive lock
    lock_fd = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        base_summary["status"] = "failed"
        base_summary["reason"] = "another_weekly_retest_is_already_running"
        base_summary["ended_at_budapest"] = now_bp()
        base_summary["switch_reason"] = "aborted_lock_held"
        if args.smoke:
            write_summary(base_summary)
        print("[weekly] Lock held by another run; exiting.", file=sys.stderr)
        sys.exit(1)

    conn = None
    try:
        write_summary(base_summary)

        if args.simulate_failure:
            raise RuntimeError("simulated_weekly_failure_for_verification")

        # Check disk space
        free_b = shutil.disk_usage(str(pathlib.Path.home())).free
        if free_b < MIN_FREE_DISK_BYTES:
            raise RuntimeError(f"Low disk space: {free_b / 1024**3:.2f} GiB free < 5.0 GiB required")

        # Avoid overlapping with monthly retrain
        wait_for_monthly_retrain()

        # Connect DB & ensure unique tournament_id
        conn, host = connect_db(load_db_env())
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM arena_tournaments WHERE tournament_id=%s", (tid,))
            if cur.fetchone():
                tid = f"weekly_{ts_tag}"
                base_summary["tournament_id"] = tid
        conn.commit()

        # Step 1: Data refresh
        if args.skip_refresh:
            feat_all = pd.read_parquet(DATA_DIR / "features_1h.parquet")
            data_end_ms = int(feat_all["close_time"].max()) + 1
            refresh_info = {"skipped": True, "data_end_ms": data_end_ms, "data_end_budapest": ms_to_bp(data_end_ms)}
        else:
            data_end_ms, refresh_info = refresh_all_data_and_features()

        base_summary["data_end_budapest"] = refresh_info["data_end_budapest"]
        base_summary["data_refresh"] = refresh_info
        write_summary(base_summary)

        # Step 2: Register tournament via arena_registry.py CLI
        if args.smoke:
            strategies = ["s03_ema_trend_pullback", "s04_donchian_breakout"]
            models = ["catboost", "xgboost"]  # xgboost pinned to linux -> guarantees server job!
            exit_modes = ["be_trail"]
            all_folds = ft20.build_monthly_folds(data_end_ms)
            folds = ["2026-09", all_folds[-1]]
            symbols = ["BTCUSDC", "ETHUSDC", "SOLUSDC", "ARBUSDC"]
        else:
            strategies = [s for s, _ in ft20.STRATEGIES]
            models = [m for m, _ in ft20.ML_MODELS]
            exit_modes = list(ft20.EXIT_MODES)
            folds = ft20.build_monthly_folds(data_end_ms)
            symbols = list(ft20.SYMBOLS)

        eval_spec = {
            "strategies": strategies,
            "models": models,
            "exit_modes": exit_modes,
            "folds": folds,
            "symbols": symbols,
        }
        reg_cmd = [
            str(VENV_PY), str(ARENA_DIR / "arena_registry.py"), "register",
            "--tournament-id", tid,
            "--code-set", "futures_top20",
            "--xgb-pin-os", "linux",
            "--lease-sec", "60",
            "--eval-spec-json", json.dumps(eval_spec),
        ]
        reg = subprocess.run(reg_cmd, cwd="/tmp", capture_output=True, text=True, timeout=60)
        if reg.returncode != 0:
            raise RuntimeError(f"arena_registry register failed: {reg.stderr or reg.stdout}")
        print(reg.stdout.strip(), flush=True)

        # Step 3: Run server extract into ft20_jobs + ft20_extract_blobs
        run_server_extract_stage(conn, tid, strategies, symbols)

        # Step 4: Wait for orchestrator + auto-workers to finish eval & aggregation
        wait_info = wait_for_tournament_done(conn, tid)
        print(f"[weekly] Tournament {tid} finished: {wait_info['counts']}", flush=True)

        # Step 5: Evaluate rolling windows & strict no-cherry-picking winner rule
        ineligible = load_ineligible_combos()
        ev = evaluate_rolling_and_compare(conn, tid, data_end_ms, active_winner, ineligible, initial_selection=bool(args.initial_selection))

        base_summary.update({
            "windows": ev["windows"],
            "jobs_per_machine": ev["jobs_per_machine"],
            "failures": ev["failures"],
            "current_winner": ev["current_winner"],
            "top5": ev["top5"],
            "best_challenger": ev["best_challenger"],
            "verdict": ev["verdict"],
            "combos_evaluated": ev["combos_evaluated"],
            "ineligible_combos": sorted(ineligible),
        })

        # Step 6: Automatic safe DEMO bot switch (only if challenger_better and not smoke/disabled)
        if ev["verdict"] == "challenger_better" and bool((ev.get("best_challenger") or {}).get("qualifies")) and not args.smoke and not args.no_auto_switch:
            bc = ev["best_challenger"]
            cand_payload = {
                "tournament_id": tid,
                "strategy_id": bc["strategy_id"],
                "strategy_name": bc["strategy_name"],
                "model_id": bc["model_id"],
                "model_name": bc["model_name"],
                "exit_mode": bc["exit_mode"],
                "exit_mode_spec": ft20.EXIT_SPECS.get(bc["exit_mode"], ""),
                "val_thr": bc["val_thr"],
                "score": bc["val_score"],
                "p1_cum_net": bc["selection"]["cum_net"],
                "p1_pf": bc["selection"]["pf"],
                "p2_cum_net": bc["check"]["cum_net"],
                "p2_pf": bc["check"]["pf"],
                "holdout_max_dd": bc["check"]["max_dd"],
                "holdout_trades": bc["check"]["trades"],
                "side": "short",
                "sideways_block": dict(_ssc.DEFAULT_SIDEWAYS_CFG),
            }
            sw = switcher.execute_safe_switch(
                candidate_winner=cand_payload,
                winner_path=WINNER_PATH,
                no_sync=True,
                restart_service=True,
                allow_live_weekly_swap=True,
            )
            if sw.get("switched") and sw.get("new_winner"):
                atomic_write_json(LEGACY_WINNER_PATH, sw["new_winner"])
            base_summary["previous_winner"] = sw["previous_winner"]
            base_summary["new_winner"] = sw["new_winner"]
            base_summary["switched"] = sw["switched"]
            base_summary["switch_reason"] = sw["reason"]
            base_summary["switch_time_budapest"] = sw["switch_time_budapest"]
            base_summary["rollback"] = sw["rollback"]
            base_summary["switch_health_check"] = sw["health_check"]
        else:
            base_summary["switched"] = False
            base_summary["new_winner"] = active_winner
            if args.smoke:
                base_summary["switch_reason"] = "smoke_mode_no_switch"
            elif args.no_auto_switch:
                base_summary["switch_reason"] = "auto_switch_disabled_by_flag"
            else:
                base_summary["switch_reason"] = "verdict_keep_current_winner"

        # Step 6B: Independent Weekly LONG Arena (Spot 31 pairs, sideways block, own winner file & swap)
        try:
            long_res = weekly_arena_long.run_long_arena(
                tid=tid,
                data_end_ms=data_end_ms,
                smoke=bool(args.smoke),
                no_auto_switch=bool(args.no_auto_switch),
            )
            base_summary["long_arena"] = long_res
            print(f"[weekly] LONG arena {tid} | verdict={long_res.get('verdict')} | switched={long_res.get('switched')}", flush=True)
        except Exception as le:
            base_summary["long_arena"] = {"status": "failed", "reason": f"{type(le).__name__}: {le}", "switched": False}
            print(f"[weekly] LONG arena FAILED (non-fatal to SHORT): {le}", file=sys.stderr, flush=True)

        # Step 7: Cleanup old weekly intermediates (non-smoke only)
        if not args.smoke:
            base_summary["cleanup"] = cleanup_old_weekly_intermediates(conn)

        base_summary["status"] = "ok"
        base_summary["ended_at_budapest"] = now_bp()
        write_summary(base_summary)
        print(f"[weekly] DONE {tid} | verdict={base_summary['verdict']} | switched={base_summary['switched']} | summary={dated_summary}", flush=True)

    except Exception as e:
        base_summary["status"] = "failed"
        base_summary["reason"] = f"{type(e).__name__}: {e}"
        base_summary["ended_at_budapest"] = now_bp()
        base_summary["switched"] = False
        base_summary["switch_reason"] = "failed_no_switch"
        write_summary(base_summary)
        print(f"[weekly] FAILED {tid}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            lock_fd.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
