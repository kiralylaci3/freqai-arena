#!/usr/bin/env python3
"""
arena_auto_worker.py — Generic persistent distributed Arena worker.

Polls PostgreSQL (freqai_arena) for pending extract/eval jobs across ANY registered tournament:
  - Auto-syncs code bundles from our own PostgreSQL server (arena_code_bundles) with strict SHA-256 verification.
  - Refuses unregistered or hash-mismatched code rather than running stale/wrong code.
  - Enforces per-tournament XGBoost OS pinning (xgb_pin_os = 'windows' or 'linux'; never mixes OSes silently).
  - Renews active job leases via background heartbeat thread; reclaims expired leases idempotently.
  - Retries quietly with backoff when the server is unreachable; never logs credentials.
  - Keeps low CPU priority and releases caches when idle to keep idle CPU & RAM minimal.
"""
import argparse
import gc
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import platform
import shutil
import signal
import socket
import sys
import threading
import time
import numpy as np
import pandas as pd
import psycopg2
import psycopg2.extras

from arena_data_guard import compute_market_data_hash, is_coordinator_worker

# Limit BLAS/OMP threads per worker process so each worker uses 1 core cleanly
for _env_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_env_var, "1")

RUNNING = True
ACTIVE_JOB = None  # (env, tid, jid, worker_id, attempt)


def _release_active_job_immediately():
    aj = ACTIVE_JOB
    if not aj:
        return
    env, tid, jid, wid, att = aj
    try:
        c_rel, _ = connect_db(env, timeout_sec=3)
        with c_rel, c_rel.cursor() as cur:
            cur.execute("""
                UPDATE ft20_jobs
                SET status='pending', worker_id=NULL, lease_expires_at=NULL,
                    error_msg=LEFT(COALESCE(error_msg,'') || ' [worker_shutdown]', 1000)
                WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s AND status='running'
            """, (tid, jid, wid, att))
        c_rel.close()
    except Exception:
        pass


def _handle_stop(signum, frame):
    global RUNNING
    RUNNING = False
    _release_active_job_immediately()


signal.signal(signal.SIGTERM, _handle_stop)
signal.signal(signal.SIGINT, _handle_stop)


def set_low_priority():
    try:
        if os.name == "nt":
            import ctypes
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(10)
    except Exception:
        pass


def load_db_env(env_path: str | None = None) -> dict:
    candidates = []
    if env_path:
        candidates.append(pathlib.Path(env_path))
    here = pathlib.Path(__file__).resolve().parent
    candidates.extend([
        here / "arena_db.env",
        here / "futures_top20" / "arena_db.env",
        pathlib.Path.home() / ".config" / "freqai-secrets" / "arena_db.env",
    ])
    for p in candidates:
        if p.exists():
            env = {}
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
            return env
    raise FileNotFoundError("arena_db.env not found")


def connect_db(env: dict, timeout_sec: int = 5):
    hosts = [env.get("ARENA_DB_HOST", "127.0.0.1")]
    fb = env.get("ARENA_DB_HOST_FALLBACK", "")
    if fb and fb not in hosts:
        hosts.append(fb)
    if "127.0.0.1" not in hosts and os.name != "nt":
        hosts.insert(0, "127.0.0.1")
    last_err = None
    for h in hosts:
        try:
            conn = psycopg2.connect(
                host=h,
                port=int(env.get("ARENA_DB_PORT", "5432")),
                dbname=env.get("ARENA_DB_NAME", "freqai_arena"),
                user=env.get("ARENA_DB_USER", "arena_worker"),
                password=env["ARENA_DB_PASS"],
                connect_timeout=timeout_sec,
                keepalives=1,
                keepalives_idle=15,
                keepalives_interval=5,
                keepalives_count=3,
            )
            return conn, h
        except Exception as e:
            last_err = e
    raise RuntimeError(f"PostgreSQL unreachable ({type(last_err).__name__})")


def canonical_bundle_hash(files_dict: dict[str, str]) -> str:
    payload = json.dumps(files_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class CodeLoader:
    """Syncs code bundles from our PostgreSQL server with strict SHA-256 verification."""

    def __init__(self, cache_dir: pathlib.Path):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._loaded: dict[tuple[str, str], dict] = {}
        self._rejected: dict[tuple[str, str], float] = {}

    def is_temporarily_rejected(self, code_set: str, code_hash: str) -> bool:
        t = self._rejected.get((code_set, code_hash))
        return t is not None and (time.time() - t) < 60.0

    def ensure_and_load(self, conn, code_set: str, code_hash: str) -> dict:
        key = (code_set, code_hash)
        if key in self._loaded:
            return self._loaded[key]

        target_dir = self.cache_dir / code_set / code_hash
        marker = target_dir / ".verified_sha256"

        if not (marker.exists() and marker.read_text(encoding="utf-8").strip() == code_hash):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT files_json, manifest_json FROM arena_code_bundles WHERE code_set=%s AND code_hash=%s",
                    (code_set, code_hash),
                )
                row = cur.fetchone()
            if not row:
                self._rejected[key] = time.time()
                raise RuntimeError(f"Code bundle not found in DB: {code_set}@{code_hash[:12]}")

            files_dict, manifest = row
            if isinstance(files_dict, str):
                files_dict = json.loads(files_dict)
            if isinstance(manifest, str):
                manifest = json.loads(manifest)

            computed = canonical_bundle_hash(files_dict)
            if computed != code_hash:
                self._rejected[key] = time.time()
                raise RuntimeError(
                    f"SHA-256 mismatch for {code_set}: expected {code_hash[:12]}, got {computed[:12]} — refusing to run"
                )

            tmp_dir = self.cache_dir / code_set / f".tmp_{code_hash}_{os.getpid()}"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir.mkdir(parents=True, exist_ok=True)
            for fname, content in files_dict.items():
                if "/" in fname or "\\" in fname or ".." in fname:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    self._rejected[key] = time.time()
                    raise RuntimeError(f"Unsafe filename in bundle: {fname}")
                (tmp_dir / fname).write_text(content, encoding="utf-8")
            (tmp_dir / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
            (tmp_dir / ".verified_sha256").write_text(code_hash, encoding="utf-8")

            if target_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                try:
                    tmp_dir.rename(target_dir)
                except OSError:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    if not (marker.exists() and marker.read_text(encoding="utf-8").strip() == code_hash):
                        raise

        manifest = json.loads((target_dir / "manifest.json").read_text(encoding="utf-8"))
        runner = manifest.get("runner", code_set)

        def load_mod(mod_file: str, unique_name: str):
            spec = importlib.util.spec_from_file_location(unique_name, str(target_dir / mod_file))
            mod = importlib.util.module_from_spec(spec)
            sys.modules[unique_name] = mod
            spec.loader.exec_module(mod)
            return mod

        old_sys_path = list(sys.path)
        sys.path.insert(0, str(target_dir))
        try:
            short = code_hash[:10]
            bundle = {"runner": runner, "dir": target_dir, "manifest": manifest}
            if runner == "futures_top20":
                bundle["ft20"] = load_mod("ft20_core.py", f"ft20_core_{short}")
            elif runner == "plugin":
                bundle["plugin"] = load_mod("arena_plugin.py", f"arena_plugin_{code_set}_{short}")
            else:
                raise RuntimeError(f"Unsupported runner type: {runner}")
        finally:
            sys.path[:] = old_sys_path

        self._loaded[key] = bundle
        return bundle


class LeaseRenewer:
    """Background daemon thread that renews a job's lease while the worker is alive."""

    def __init__(self, env: dict, tid: str, job_id: str, worker_id: str, attempt: int, lease_sec: int):
        self.env = env
        self.tid = tid
        self.job_id = job_id
        self.worker_id = worker_id
        self.attempt = attempt
        self.lease_sec = lease_sec
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _run(self):
        interval = 10.0
        while not self._stop.wait(interval):
            conn = None
            try:
                conn, _ = connect_db(self.env, timeout_sec=3)
                with conn, conn.cursor() as cur:
                    cur.execute("""
                        UPDATE ft20_jobs
                        SET lease_expires_at = NOW() + (%s || ' seconds')::interval
                        WHERE tournament_id = %s AND job_id = %s AND worker_id = %s AND attempt = %s AND status = 'running'
                    """, (str(self.lease_sec), self.tid, self.job_id, self.worker_id, self.attempt))
            except Exception:
                pass
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass


def update_worker_heartbeat(conn, worker_id: str, os_family: str, status: str, tid: str | None, jid: str | None, jobs_done: int):
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO arena_auto_workers (worker_id, hostname, os_family, pid, status, current_tid, current_job_id, last_seen, jobs_done)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s)
                ON CONFLICT (worker_id)
                DO UPDATE SET hostname=EXCLUDED.hostname, os_family=EXCLUDED.os_family, pid=EXCLUDED.pid,
                              status=EXCLUDED.status, current_tid=EXCLUDED.current_tid, current_job_id=EXCLUDED.current_job_id,
                              last_seen=NOW(), jobs_done=EXCLUDED.jobs_done
            """, (worker_id, socket.gethostname(), os_family, os.getpid(), status, tid, jid, jobs_done))
    except Exception:
        pass


def claim_next_job(conn, worker_id: str, worker_os: str, coordinator: bool | None = None):
    if coordinator is None:
        coordinator = is_coordinator_worker()
    with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            UPDATE ft20_jobs j
            SET status = 'pending', worker_id = NULL, lease_expires_at = NULL,
                error_msg = LEFT(COALESCE(j.error_msg, '') || ' [lease_expired]', 1000)
            FROM arena_tournaments t
            WHERE j.tournament_id = t.tournament_id
              AND j.status = 'running'
              AND j.lease_expires_at < NOW()
        """)
        cur.execute("""
            WITH next_job AS (
                SELECT j.tournament_id, j.job_id, t.code_set, t.code_hash, t.xgb_pin_os, t.lease_sec, t.data_hash
                FROM ft20_jobs j
                JOIN arena_tournaments t ON t.tournament_id = j.tournament_id
                WHERE j.status = 'pending'
                  AND (
                      j.stage != 'extract'
                      OR %s
                  )
                  AND (
                      j.stage != 'eval'
                      OR COALESCE(j.payload_json::jsonb->>'model_id', '') != 'xgboost'
                      OR t.xgb_pin_os = %s
                  )
                ORDER BY t.priority ASC, t.created_at ASC,
                         CASE WHEN j.stage = 'extract' THEN 0 ELSE 1 END ASC,
                         j.job_id ASC
                FOR UPDATE OF j SKIP LOCKED
                LIMIT 1
            )
            UPDATE ft20_jobs j
            SET status = 'running',
                worker_id = %s,
                attempt = j.attempt + 1,
                started_at = NOW(),
                lease_expires_at = NOW() + (nj.lease_sec || ' seconds')::interval
            FROM next_job nj
            WHERE j.tournament_id = nj.tournament_id AND j.job_id = nj.job_id
            RETURNING j.tournament_id, j.job_id, j.stage, j.payload_json, j.attempt,
                      nj.code_set, nj.code_hash, nj.xgb_pin_os, nj.lease_sec, nj.data_hash
        """, (coordinator, worker_os, worker_id))
        row = cur.fetchone()
        return dict(row) if row else None


def execute_job(conn, job: dict, bundle: dict, data_dir: pathlib.Path, caches: dict):
    tid = job["tournament_id"]
    stage = job["stage"]
    payload = json.loads(job["payload_json"])
    runner = bundle["runner"]

    if runner == "plugin":
        plugin = bundle["plugin"]
        if stage == "extract":
            return plugin.run_extract(payload, {"conn": conn, "tid": tid, "data_dir": str(data_dir), "caches": caches})
        elif stage == "eval":
            return plugin.run_eval(payload, {"conn": conn, "tid": tid, "data_dir": str(data_dir), "caches": caches})
        raise ValueError(f"Unknown stage: {stage}")

    ft20 = bundle["ft20"]
    if stage == "extract":
        if not is_coordinator_worker():
            raise RuntimeError("Extract jobs run only on the coordinator machine that owns the fresh market data")
        expected_hash = str(job.get("data_hash") or "")
        local_hash = compute_market_data_hash(data_dir)
        if expected_hash and local_hash != expected_hash:
            raise RuntimeError("Coordinator market data hash does not match the tournament data hash")
        if caches.get("feat_hash") != local_hash or "feat_by_sym" not in caches:
            feat_all = pd.read_parquet(data_dir / "features_1h.parquet")
            caches["feat_by_sym"] = {
                s: g.sort_values("close_time").reset_index(drop=True)
                for s, g in feat_all.groupby("symbol")
            }
            caches["feat_hash"] = local_hash
            caches.pop("m1_cache", None)
        sym = payload["symbol"]
        sid = payload["strategy_id"]
        df = ft20.extract_pair_strategy(sym, sid, caches["feat_by_sym"][sym], str(data_dir))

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
        if "net_pub" in df.columns:
            sig["net_pub_sum"] = round(float(df["net_pub"].sum()), 4) if len(df) else 0.0
        sig["data_hash"] = local_hash
        rhash = ft20.canonical_hash(sig)
        return {"type": "extract", "sid": sid, "sym": sym, "rows": len(df), "pbytes": pbytes, "rhash": rhash, "rjson": json.dumps(sig), "data_hash": local_hash}

    elif stage == "eval":
        sid = payload["strategy_id"]
        mid = payload["model_id"]
        emode = payload["exit_mode"]
        fid = payload["fold_id"]
        cache_key = (tid, sid)
        strat_cache = caches.setdefault("strat_cache", {})
        if cache_key not in strat_cache:
            if len(strat_cache) >= 4:
                oldest = next(iter(strat_cache))
                del strat_cache[oldest]
                gc.collect()
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT symbol, parquet_bytes FROM ft20_extract_blobs
                    WHERE tournament_id=%s AND strategy_id=%s ORDER BY symbol
                """, (tid, sid))
                parts = [pd.read_parquet(io.BytesIO(bytes(b))) for _, b in cur.fetchall()]
            if not parts:
                raise RuntimeError(f"No extract blobs found for {tid}/{sid}")
            strat_cache[cache_key] = pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)

        res = ft20.eval_single_fold(strat_cache[cache_key], mid, emode, fid)
        rhash = ft20.canonical_hash(res)
        return {"type": "eval", "rhash": rhash, "rjson": json.dumps(res, separators=(",", ":"))}

    raise ValueError(f"Unknown stage: {stage}")


def run_daemon(worker_id: str, data_dir: pathlib.Path, cache_dir: pathlib.Path, poll_sec: float, env_path: str | None):
    set_low_priority()
    worker_os = "windows" if platform.system() == "Windows" else "linux"
    env = load_db_env(env_path)
    loader = CodeLoader(cache_dir)
    caches: dict = {}

    conn = None
    backoff = 2.0
    disconnected_logged = False
    jobs_done = 0
    last_hb = 0.0
    last_work = time.time()

    print(f"[auto-worker {worker_id}] starting os={worker_os} pid={os.getpid()} poll={poll_sec}s", flush=True)

    while RUNNING:
        if conn is None:
            try:
                conn, host = connect_db(env, timeout_sec=5)
                backoff = 2.0
                if disconnected_logged:
                    print(f"[auto-worker {worker_id}] reconnected to PG {host}", flush=True)
                    disconnected_logged = False
                else:
                    print(f"[auto-worker {worker_id}] connected to PG {host}", flush=True)
                update_worker_heartbeat(conn, worker_id, worker_os, "idle", None, None, jobs_done)
                last_hb = time.time()
            except Exception as e:
                if not disconnected_logged:
                    print(f"[auto-worker {worker_id}] PG unreachable, retrying quietly ({type(e).__name__})", flush=True)
                    disconnected_logged = True
                time.sleep(backoff)
                backoff = min(15.0, backoff * 1.5)
                continue

        try:
            job = claim_next_job(conn, worker_id, worker_os, coordinator=is_coordinator_worker())
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
            time.sleep(1.0)
            continue

        if job is None:
            now = time.time()
            if (now - last_hb) >= 30.0:
                update_worker_heartbeat(conn, worker_id, worker_os, "idle", None, None, jobs_done)
                last_hb = now
            if caches and (now - last_work) >= 120.0:
                caches.clear()
                gc.collect()
            time.sleep(poll_sec)
            continue

        tid = job["tournament_id"]
        jid = job["job_id"]
        attempt = job["attempt"]
        code_set = job["code_set"]
        code_hash = job["code_hash"]
        lease_sec = int(job["lease_sec"])
        last_work = time.time()

        try:
            if loader.is_temporarily_rejected(code_set, code_hash):
                raise RuntimeError(f"Code {code_set}@{code_hash[:12]} temporarily rejected")
            bundle = loader.ensure_and_load(conn, code_set, code_hash)
        except Exception as e:
            print(f"[auto-worker {worker_id}] REFUSED {tid}/{jid}: {e}", flush=True)
            try:
                with conn, conn.cursor() as cur:
                    cur.execute("""
                        UPDATE ft20_jobs
                        SET status='pending', worker_id=NULL, lease_expires_at=NULL,
                            error_msg=LEFT(COALESCE(error_msg,'') || ' [code_refused:' || %s || ']', 1000)
                        WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s
                    """, (str(e)[:120], tid, jid, worker_id, attempt))
            except Exception:
                pass
            time.sleep(2.0)
            continue

        global ACTIVE_JOB
        ACTIVE_JOB = (env, tid, jid, worker_id, attempt)
        renewer = LeaseRenewer(env, tid, jid, worker_id, attempt, lease_sec)
        renewer.start()
        tj0 = time.time()
        try:
            out = execute_job(conn, job, bundle, data_dir, caches)
            dur_ms = int((time.time() - tj0) * 1000)
            with conn, conn.cursor() as cur:
                if out["type"] == "extract":
                    cur.execute("""
                        INSERT INTO ft20_extract_blobs (tournament_id, strategy_id, symbol, row_count, result_hash, parquet_bytes)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (tournament_id, strategy_id, symbol)
                        DO UPDATE SET row_count=EXCLUDED.row_count, result_hash=EXCLUDED.result_hash, parquet_bytes=EXCLUDED.parquet_bytes
                    """, (tid, out["sid"], out["sym"], out["rows"], out["rhash"], psycopg2.Binary(out["pbytes"])))
                cur.execute("""
                    UPDATE ft20_jobs
                    SET status='done', finished_at=NOW(), lease_expires_at=NULL, duration_ms=%s, result_hash=%s, result_json=%s
                    WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s AND status='running'
                """, (dur_ms, out["rhash"], out["rjson"], tid, jid, worker_id, attempt))
                updated = cur.rowcount
            if updated == 1:
                jobs_done += 1
                if jobs_done % 50 == 0 or jobs_done <= 3:
                    print(f"[auto-worker {worker_id}] done={jobs_done} last={tid}/{jid} ({dur_ms}ms)", flush=True)
            else:
                print(f"[auto-worker {worker_id}] stale completion ignored for {tid}/{jid} attempt={attempt}", flush=True)
            if (time.time() - last_hb) >= 15.0:
                update_worker_heartbeat(conn, worker_id, worker_os, "busy", tid, jid, jobs_done)
                last_hb = time.time()
        except Exception as e:
            print(f"[auto-worker {worker_id}] ERROR {tid}/{jid}: {type(e).__name__}: {e}", flush=True)
            try:
                with conn, conn.cursor() as cur:
                    cur.execute("""
                        UPDATE ft20_jobs
                        SET status='pending', worker_id=NULL, lease_expires_at=NULL,
                            error_msg=LEFT(COALESCE(error_msg,'') || ' [' || %s || ']', 1000)
                        WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s
                    """, (f"{type(e).__name__}:{e}"[:150], tid, jid, worker_id, attempt))
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            time.sleep(0.5)
        finally:
            renewer.stop()
            ACTIVE_JOB = None
            if not RUNNING:
                try:
                    c_rel, _ = connect_db(env, timeout_sec=3)
                    with c_rel, c_rel.cursor() as cur:
                        cur.execute("""
                            UPDATE ft20_jobs
                            SET status='pending', worker_id=NULL, lease_expires_at=NULL,
                                error_msg=LEFT(COALESCE(error_msg,'') || ' [worker_shutdown]', 1000)
                            WHERE tournament_id=%s AND job_id=%s AND worker_id=%s AND attempt=%s AND status='running'
                        """, (tid, jid, worker_id, attempt))
                    c_rel.close()
                except Exception:
                    pass

    if conn:
        update_worker_heartbeat(conn, worker_id, worker_os, "stopped", None, None, jobs_done)
        try:
            conn.close()
        except Exception:
            pass
    print(f"[auto-worker {worker_id}] stopped cleanly | jobs_done={jobs_done}", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Generic persistent distributed Arena worker")
    ap.add_argument("--worker-id", default=f"{socket.gethostname()}-w1")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--poll-sec", type=float, default=3.0)
    ap.add_argument("--env-path", default=None)
    args = ap.parse_args()
    run_daemon(args.worker_id, pathlib.Path(args.data_dir), pathlib.Path(args.cache_dir), args.poll_sec, args.env_path)


if __name__ == "__main__":
    main()
