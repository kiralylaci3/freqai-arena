#!/usr/bin/env python3
"""
switch_demo_winner.py — Safe automatic DEMO bot winner switcher with pre-training,
atomic active_winner_futures.json update, Freqtrade REST API health check, and
automatic rollback to the previous winner on ANY failure.

Switches the single active-mode bot on port 8080. Never runs two mode bots at once.
"""
import argparse
import base64
import datetime
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

BUDAPEST_TZ = ZoneInfo("Europe/Budapest")
FREQTRADE_DIR = pathlib.Path(os.environ.get("FREQTRADE_DIR", str(pathlib.Path.home() / "freqtrade")))
ARENA_DIR = FREQTRADE_DIR / "arena"
VENV_PY = FREQTRADE_DIR / ".venv" / "bin" / "python"
TRAINER_SCRIPT = ARENA_DIR / "train_ft20_winner.py"
DEFAULT_WINNER_PATH = ARENA_DIR / "active_winner_futures.json"
def _default_config_path() -> pathlib.Path:
    state = pathlib.Path(os.environ.get("STATE_DIR", str(pathlib.Path.home() / ".local/share/freqai-arena"))) / "trading_mode.json"
    mapping = {
        "local_demo": "config_arena_local_demo.json",
        "binance_demo": "config_arena_futures.json",
        "live": "config_arena_live.json",
    }
    mode = "binance_demo"
    if state.exists():
        try:
            mode = json.loads(state.read_text(encoding="utf-8")).get("mode") or mode
        except Exception:
            pass
    return FREQTRADE_DIR / "user_data" / mapping.get(mode, "config_arena_futures.json")


DEFAULT_CONFIG_PATH = _default_config_path()
DEFAULT_MODELS_BASE = FREQTRADE_DIR / "user_data" / "models" / "ft20_winners"
DEFAULT_SERVICE_NAME = "freqtrade-arena.service"

FORBIDDEN_SERVICES = {"freqtrade-arena-live.service", "freqtrade-futures.service", "freqtrade.service"}


def now_budapest_iso() -> str:
    return datetime.datetime.now(BUDAPEST_TZ).isoformat()


def atomic_write_json(path: pathlib.Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp_{os.getpid()}_{path.name}"
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _api_get(port: int, endpoint: str, username: str, password: str, timeout: float = 5.0):
    url = f"http://127.0.0.1:{port}/api/v1/{endpoint.lstrip('/')}"
    req = urllib.request.Request(url)
    if username or password:
        tok = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {tok}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def read_api_creds(config_path: pathlib.Path) -> tuple[int, str, str]:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    api = cfg.get("api_server", {})
    port = int(api.get("listen_port", 8080))
    user = str(api.get("username", "freqtrader"))
    pw = str(api.get("password", ""))
    return port, user, pw


def ensure_active_config_order_types(config_path: pathlib.Path) -> None:
    """Keep exchange stoploss settings when a weekly winner switch reads the active config."""
    try:
        import sys
        scripts = pathlib.Path(__file__).resolve().parent.parent / "scripts"
        for p in (str(scripts), str(FREQTRADE_DIR)):
            if p not in sys.path:
                sys.path.insert(0, p)
        import trading_mode as tm  # type: ignore
        mode = tm.load_mode().get("mode") or "binance_demo"
        tm.ensure_config_trading_blocks(config_path, mode)
    except Exception:
        pass


def check_bot_health(
    config_path: pathlib.Path,
    expected_strategy_class: str = "GrokArenaFuturesGenericV1",
    expected_model_path: pathlib.Path | None = None,
    service_name: str | None = DEFAULT_SERVICE_NAME,
    since_ts: float | None = None,
    timeout_sec: int = 35,
) -> tuple[bool, dict]:
    """Verify bot REST API is up, running, right strategy loaded, pairs present, model readable, no service errors."""
    port, user, pw = read_api_creds(config_path)
    details: dict = {"port": port, "checks": {}}
    deadline = time.time() + timeout_sec
    last_err = None

    while time.time() < deadline:
        try:
            st_ping, ping = _api_get(port, "ping", user, pw, timeout=4.0)
            if st_ping != 200 or ping.get("status") != "pong":
                last_err = f"ping failed: {ping}"
                time.sleep(2.0)
                continue
            details["checks"]["ping"] = True

            _, show_cfg = _api_get(port, "show_config", user, pw, timeout=4.0)
            state = str(show_cfg.get("state", "")).lower()
            strat_cls = str(show_cfg.get("strategy", ""))
            details["checks"]["state"] = state
            details["checks"]["strategy"] = strat_cls
            if state != "running":
                last_err = f"bot state is '{state}', expected 'running'"
                time.sleep(2.0)
                continue
            if expected_strategy_class and strat_cls != expected_strategy_class:
                return False, {**details, "error": f"wrong strategy class loaded: {strat_cls} != {expected_strategy_class}"}

            _, wl = _api_get(port, "whitelist", user, pw, timeout=4.0)
            wl_len = int(wl.get("length", len(wl.get("whitelist", []))))
            details["checks"]["whitelist_count"] = wl_len
            if wl_len < 1:
                last_err = "whitelist empty"
                time.sleep(2.0)
                continue

            _, status = _api_get(port, "status", user, pw, timeout=4.0)
            details["checks"]["open_trades"] = len(status) if isinstance(status, list) else -1

            if expected_model_path is not None and not expected_model_path.exists():
                return False, {**details, "error": f"model file missing: {expected_model_path}"}

            if service_name:
                if service_name in FORBIDDEN_SERVICES:
                    return False, {**details, "error": f"forbidden service: {service_name}"}
                r_act = subprocess.run(
                    ["systemctl", "--user", "is-active", service_name],
                    capture_output=True, text=True, timeout=5,
                )
                if r_act.stdout.strip() != "active":
                    last_err = f"service {service_name} not active: {r_act.stdout.strip()}"
                    time.sleep(2.0)
                    continue
                if since_ts is not None:
                    since_str = datetime.datetime.fromtimestamp(since_ts).strftime("%Y-%m-%d %H:%M:%S")
                    r_log = subprocess.run(
                        ["journalctl", "--user", "-u", service_name, "--since", since_str, "--no-pager", "-n", "80"],
                        capture_output=True, text=True, timeout=8,
                    )
                    bad_lines = [
                        ln for ln in r_log.stdout.splitlines()
                        if (" - ERROR - " in ln or "Traceback (most recent call last)" in ln or "Failed loading model" in ln or "Failed loading winner spec" in ln)
                    ]
                    details["checks"]["recent_error_lines"] = len(bad_lines)
                    if bad_lines:
                        return False, {**details, "error": f"service log errors: {bad_lines[-1][:200]}"}

            details["healthy"] = True
            return True, details
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(2.0)

    details["healthy"] = False
    details["error"] = last_err or "health check timeout"
    return False, details


def execute_safe_switch(
    candidate_winner: dict,
    winner_path: pathlib.Path = DEFAULT_WINNER_PATH,
    config_path: pathlib.Path = DEFAULT_CONFIG_PATH,
    models_base: pathlib.Path = DEFAULT_MODELS_BASE,
    service_name: str | None = DEFAULT_SERVICE_NAME,
    expected_strategy_class: str = "GrokArenaFuturesGenericV1",
    no_sync: bool = True,
    restart_service: bool = False,
    simulate_health_failure: bool = False,
    skip_train: bool = False,
    start_if_stopped: bool = False,
) -> dict:
    """
    Full safe switch with automatic rollback:
      1. Snapshot previous winner JSON
      2. Train & validate candidate model first (unless skip_train with existing model_path)
      3. Atomically update winner_path
      4. Optionally restart DEMO service (only if restart_service=True; hot-reload normally suffices)
      5. Health-check bot API + service logs
      6. On ANY failure -> atomically restore previous winner JSON + re-verify health
    """
    if service_name and service_name in FORBIDDEN_SERVICES:
        raise ValueError(f"Refusing to touch forbidden service: {service_name}")

    ensure_active_config_order_types(config_path)
    prev_winner = json.loads(winner_path.read_text(encoding="utf-8")) if winner_path.exists() else {}
    switch_start = time.time()
    result = {
        "previous_winner": prev_winner,
        "new_winner": None,
        "switched": False,
        "reason": "",
        "switch_time_budapest": None,
        "health_check": None,
        "rollback": {"triggered": False, "restored_ok": None, "reason": None},
    }

    sid = str(candidate_winner["strategy_id"])
    mid = str(candidate_winner["model_id"])
    emode = str(candidate_winner["exit_mode"])
    thr = float(candidate_winner["val_thr"])
    tid = str(candidate_winner.get("tournament_id", "weekly"))

    # Step 1: Pre-train & validate candidate model BEFORE touching winner_path
    if skip_train and candidate_winner.get("model_path") and pathlib.Path(candidate_winner["model_path"]).exists():
        model_path = pathlib.Path(candidate_winner["model_path"])
    else:
        out_dir = models_base / f"{tid}_{sid}_{mid}_{emode}"
        cmd = [
            str(VENV_PY), str(TRAINER_SCRIPT),
            "--strategy-id", sid,
            "--model-id", mid,
            "--exit-mode", emode,
            "--threshold", str(thr),
            "--tournament-id", tid,
            "--out-dir", str(out_dir),
        ]
        if no_sync:
            cmd.append("--no-sync")
        proc = subprocess.run(cmd, cwd="/tmp", capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "trainer failed").strip()[-300:]
            result["reason"] = f"pre_train_failed: {err}"
            return result
        meta = json.loads(proc.stdout.strip().splitlines()[-1] if not proc.stdout.strip().startswith("{") else proc.stdout)
        model_path = pathlib.Path(meta["model_path"])

    new_winner = dict(candidate_winner)
    new_winner["model_path"] = str(model_path)
    new_winner["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Step 2: Save previous winner backup & atomically write new winner
    prev_backup = winner_path.parent / f"{winner_path.name}.prev"
    if prev_winner:
        atomic_write_json(prev_backup, prev_winner)
    atomic_write_json(winner_path, new_winner)

    # Step 3: Restart the active-mode service only if requested, or start it when allowed.
    service_was_active = False
    if service_name:
        r_act = subprocess.run(["systemctl", "--user", "is-active", service_name], capture_output=True, text=True, timeout=5)
        service_was_active = r_act.stdout.strip() == "active"
        if restart_service or (start_if_stopped and not service_was_active):
            subprocess.run(["systemctl", "--user", "enable", "--now", service_name], check=False, timeout=30)
            time.sleep(3.0)
            service_was_active = True

    # Step 4: Health check only when the bot is supposed to be running.
    if simulate_health_failure:
        ok, hdetails = False, {"healthy": False, "error": "simulated_health_check_failure"}
    elif service_name and not service_was_active and not start_if_stopped:
        ok, hdetails = True, {"healthy": True, "skipped": "bot_not_running"}
    else:
        ok, hdetails = check_bot_health(
            config_path=config_path,
            expected_strategy_class=expected_strategy_class,
            expected_model_path=model_path,
            service_name=service_name,
            since_ts=switch_start,
            timeout_sec=35,
        )
    result["health_check"] = hdetails

    if ok:
        result["new_winner"] = new_winner
        result["switched"] = True
        result["reason"] = "challenger_passed_and_health_verified"
        result["switch_time_budapest"] = now_budapest_iso()
        return result

    # Step 5: Automatic rollback on failure
    rb_reason = hdetails.get("error", "health_check_failed")
    result["rollback"]["triggered"] = True
    result["rollback"]["reason"] = rb_reason
    try:
        if prev_winner:
            atomic_write_json(winner_path, prev_winner)
        if service_name and restart_service:
            subprocess.run(["systemctl", "--user", "restart", service_name], check=False, timeout=30)
            time.sleep(3.0)
        rb_ok, rb_details = check_bot_health(
            config_path=config_path,
            expected_strategy_class=expected_strategy_class,
            expected_model_path=pathlib.Path(prev_winner["model_path"]) if prev_winner.get("model_path") else None,
            service_name=service_name,
            since_ts=time.time() - 2,
            timeout_sec=30,
        )
        result["rollback"]["restored_ok"] = bool(rb_ok)
        result["rollback"]["post_rollback_health"] = rb_details
    except Exception as e:
        result["rollback"]["restored_ok"] = False
        result["rollback"]["restore_error"] = f"{type(e).__name__}: {e}"

    result["new_winner"] = prev_winner
    result["switched"] = False
    result["reason"] = f"rolled_back: {rb_reason}"
    result["switch_time_budapest"] = now_budapest_iso()
    return result


def main():
    ap = argparse.ArgumentParser(description="Safe DEMO winner switcher with rollback")
    ap.add_argument("--candidate-json", required=True)
    ap.add_argument("--winner-path", default=str(DEFAULT_WINNER_PATH))
    ap.add_argument("--config-path", default=str(DEFAULT_CONFIG_PATH))
    ap.add_argument("--service-name", default=DEFAULT_SERVICE_NAME)
    ap.add_argument("--no-service", action="store_true")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--simulate-health-failure", action="store_true")
    ap.add_argument("--skip-train", action="store_true")
    args = ap.parse_args()

    cand = json.loads(pathlib.Path(args.candidate_json).read_text(encoding="utf-8"))
    out = execute_safe_switch(
        candidate_winner=cand,
        winner_path=pathlib.Path(args.winner_path),
        config_path=pathlib.Path(args.config_path),
        service_name=None if args.no_service else args.service_name,
        restart_service=args.restart,
        simulate_health_failure=args.simulate_health_failure,
        skip_train=args.skip_train,
    )
    print(json.dumps(out, indent=2))
    if not out["switched"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
