#!/usr/bin/env python3
"""
arena_worker_supervisor.py — Cross-platform supervisor for distributed Arena auto-workers
(Windows 10/11 and Linux).

- Launches N child processes of arena_auto_worker.py (1 core per worker, low priority).
- Automatically restarts crashed children with short backoff.
- Forwards SIGINT / SIGTERM cleanly so workers release active job leases immediately.
- Lease duration (60 s) and heartbeat interval (10 s) are enforced by arena_auto_worker.py.
- XGBoost jobs remain pinned to Linux (the always-on coordinator server).
"""
import argparse
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time

STOP = False


def _on_signal(_signum, _frame):
    global STOP
    STOP = True


def main():
    ap = argparse.ArgumentParser(description="FreqAI Arena Worker Supervisor")
    ap.add_argument("--workers", type=int, default=2, help="Number of worker processes to run")
    ap.add_argument("--prefix", default=socket.gethostname().lower(), help="Worker ID prefix (e.g. laptop, i7pc)")
    ap.add_argument("--poll-sec", type=float, default=3.0, help="Idle poll interval in seconds")
    ap.add_argument("--env", default=None, help="Path to arena_db.env")
    ap.add_argument("--data-dir", default=None, help="Path to futures_top20/data directory")
    ap.add_argument("--cache-dir", default=None, help="Path to code_cache directory")
    ap.add_argument("--worker-script", default=None, help="Path to arena_auto_worker.py")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    base = pathlib.Path(__file__).resolve().parent
    worker_script = pathlib.Path(args.worker_script) if args.worker_script else (base / "arena_auto_worker.py")
    if not worker_script.exists():
        worker_script = base.parent / "arena" / "arena_auto_worker.py"
    data_dir = pathlib.Path(args.data_dir) if args.data_dir else (base / "futures_top20" / "data")
    cache_dir = pathlib.Path(args.cache_dir) if args.cache_dir else (base / "code_cache")
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    env_path = args.env
    if not env_path:
        for cand in (base / "arena_db.env", base / "futures_top20" / "arena_db.env"):
            if cand.exists():
                env_path = str(cand)
                break

    child_env = os.environ.copy()
    for v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        child_env[v] = "1"
    child_env["PYTHONUNBUFFERED"] = "1"

    procs: dict[str, subprocess.Popen] = {}

    def spawn(wid: str) -> subprocess.Popen:
        cmd = [
            sys.executable,
            str(worker_script),
            "--worker-id", wid,
            "--data-dir", str(data_dir),
            "--cache-dir", str(cache_dir),
            "--poll-sec", str(args.poll_sec),
        ]
        if env_path:
            cmd.extend(["--env", env_path])
        kwargs = {"env": child_env}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        return subprocess.Popen(cmd, **kwargs)

    worker_ids = [f"{args.prefix}-w{i}" for i in range(1, max(1, args.workers) + 1)]
    for wid in worker_ids:
        procs[wid] = spawn(wid)

    try:
        while not STOP:
            for wid in worker_ids:
                p = procs[wid]
                if p.poll() is not None and not STOP:
                    time.sleep(2.0)
                    if not STOP:
                        procs[wid] = spawn(wid)
            time.sleep(2.0)
    finally:
        for p in procs.values():
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        deadline = time.time() + 8.0
        for p in procs.values():
            rem = max(0.2, deadline - time.time())
            try:
                p.wait(timeout=rem)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
