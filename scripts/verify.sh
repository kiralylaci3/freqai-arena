#!/usr/bin/env bash
# FreqAI Arena — Standalone post-install & runtime verification
# Prints a plain English [OK] / [FAIL] checklist with actionable fixes.
set -uo pipefail

export FREQTRADE_DIR="${FREQTRADE_DIR:-$HOME/freqtrade}"
SECRETS_DIR="${SECRETS_DIR:-$HOME/.config/freqai-secrets}"
SKIP_SYSTEMD=0
SKIP_WEBUI=0
SKIP_DATA_MODEL=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --freqtrade-dir) FREQTRADE_DIR="$2"; shift 2 ;;
    --secrets-dir) SECRETS_DIR="$2"; shift 2 ;;
    --skip-systemd) SKIP_SYSTEMD=1; shift ;;
    --skip-webui) SKIP_WEBUI=1; shift ;;
    --skip-data-model) SKIP_DATA_MODEL=1; shift ;;
    -h|--help)
      echo "Usage: ./scripts/verify.sh [--freqtrade-dir DIR] [--secrets-dir DIR] [--skip-systemd] [--skip-webui] [--skip-data-model]"
      exit 0 ;;
    *) shift ;;
  esac
done

PASS=0
FAIL=0

ok() {
  echo "[OK]   $1"
  PASS=$((PASS + 1))
}

fail() {
  echo "[FAIL] $1"
  echo "       Fix: $2"
  FAIL=$((FAIL + 1))
}

echo "============================================================"
echo " FreqAI Arena — System Verification"
echo "============================================================"

# 1. Python venv & pinned packages
VENV_PY="$FREQTRADE_DIR/.venv/bin/python"
if [[ -x "$VENV_PY" ]]; then
  PY_VER="$("$VENV_PY" --version 2>&1 || true)"
  ok "Python venv present ($PY_VER)"
else
  fail "Python venv missing at $VENV_PY" "Re-run ./install.sh to create the Python 3.12 virtual environment."
fi

if [[ -x "$VENV_PY" ]]; then
  PKG_OUT="$("$VENV_PY" - <<'PY' 2>&1 || true
import importlib, importlib.metadata as m
required = [
    ("freqtrade", "freqtrade", "2026.11"),
    ("catboost", "catboost", "1.2.10"),
    ("lightgbm", "lightgbm", "4.7.0"),
    ("xgboost", "xgboost", "3.4.1"),
    ("sklearn", "scikit-learn", "1.9.1"),
    ("numpy", "numpy", "2.5.5"),
    ("pandas", "pandas", "3.1.2"),
    ("psycopg2", "psycopg2-binary", "2.9.13"),
    ("pyarrow", "pyarrow", "26.0.1"),
    ("ccxt", "ccxt", "4.5.98"),
]
bad = []
for mod, dist, expected in required:
    try:
        importlib.import_module(mod)
        ver = m.version(dist)
        if ver != expected:
            bad.append(f"{dist}=={ver} (expected {expected})")
    except Exception as e:
        bad.append(f"{dist}: {type(e).__name__}: {e}")
if bad:
    print("BAD:" + "; ".join(bad))
else:
    print("ALL_OK")
PY
)"
  if [[ "$PKG_OUT" == "ALL_OK" ]]; then
    ok "All core Python packages imported and pinned versions match (freqtrade 2026.11, catboost 1.2.10, lightgbm 4.7.0, xgboost 3.4.1, etc.)"
  else
    fail "Python package check failed: ${PKG_OUT#BAD:}" "Re-run ./install.sh (or uv pip install -r requirements-lock.txt into $FREQTRADE_DIR/.venv)."
  fi
fi

# 2. All 12 strategies, generic live strategy, weekly retest & active winner
if [[ -f "$FREQTRADE_DIR/arena/futures_top20/ft20_core.py" && -f "$FREQTRADE_DIR/user_data/strategies/GrokArenaFuturesGenericV1.py" ]]; then
  STRAT_COUNT="$("$VENV_PY" -c "import sys; sys.path.insert(0, '$FREQTRADE_DIR/arena/futures_top20'); import ft20_core as s; print(len(getattr(s, 'STRATEGIES', [])))" 2>/dev/null || echo 0)"
  if [[ "$STRAT_COUNT" -eq 12 ]]; then
    ok "All 12 Arena strategies loaded + generic strategy GrokArenaFuturesGenericV1.py present"
  else
    fail "Expected 12 strategies in ft20_core.py, found $STRAT_COUNT" "Re-run ./install.sh to sync arena/ and strategies/."
  fi
else
  fail "Strategy files missing in $FREQTRADE_DIR" "Re-run ./install.sh."
fi

for script in \
  "$FREQTRADE_DIR/arena/weekly_arena_retest.py" \
  "$FREQTRADE_DIR/arena/switch_demo_winner.py" \
  "$FREQTRADE_DIR/arena/verify_ft20_parity.py" \
  "$FREQTRADE_DIR/arena/train_ft20_winner.py" \
  "$FREQTRADE_DIR/arena/arena_orchestrator.py" \
  "$FREQTRADE_DIR/arena/futures_top20/download_fapi_1m.py"; do
  if [[ -f "$script" ]]; then
    ok "Core Arena script present: $(basename "$script")"
  else
    fail "Missing core Arena script: $script" "Re-run ./install.sh."
  fi
done

MODE_LABEL="unset"
if [[ -f "$HOME/.local/share/freqai-arena/trading_mode.json" ]]; then
  MODE_LABEL="$(python3 -c 'import json,sys; m=json.load(open(sys.argv[1])).get("mode",""); print({"local_demo":"Local demo","binance_demo":"Binance demo","live":"LIVE"}.get(m,"unset"))' "$HOME/.local/share/freqai-arena/trading_mode.json" 2>/dev/null || echo unset)"
fi
ok "Active trading mode: $MODE_LABEL"

if [[ -f "$FREQTRADE_DIR/ftdash_rsi.py" && -x "$HOME/.local/bin/ftdash-rsi" ]]; then
  ok "Model score table launcher present"
else
  fail "Model score table is missing" "Re-run ./install.sh to deploy ftdash_rsi.py and ftdash-rsi."
fi
if [[ -f "$FREQTRADE_DIR/trade_sound.py" ]]; then
  ok "Optional open/close sound watcher present"
else
  fail "trade_sound.py is missing" "Re-run ./install.sh."
fi
CFG_CHECK=""
if [[ -x "$VENV_PY" ]]; then
  CFG_CHECK="$("$VENV_PY" - <<'PY' 2>&1 || true
import json, os, pathlib
ft = pathlib.Path(os.environ["FREQTRADE_DIR"])
state = pathlib.Path.home() / ".local/share/freqai-arena/trading_mode.json"
mode = "local_demo"
credit = False
if state.exists():
    data = json.loads(state.read_text(encoding="utf-8"))
    mode = data.get("mode") or mode
    credit = bool(data.get("credit_mode")) and mode == "live"
names = {
    "local_demo": "config_arena_local_demo.json",
    "binance_demo": "config_arena_futures.json",
    "live": "config_arena_live.json",
}
path = ft / "user_data" / names.get(mode, names["local_demo"])
if not path.exists():
    print("BAD:missing config")
    raise SystemExit(0)
cfg = json.loads(path.read_text(encoding="utf-8"))
pairs = (cfg.get("exchange") or {}).get("pair_whitelist") or []
errs = []
if len(pairs) != 39 or "BTC/USDC:USDC" not in pairs:
    errs.append(f"whitelist has {len(pairs)} pairs")
if cfg.get("force_entry_enable") is not True:
    errs.append("force_entry_enable is not true")
if (cfg.get("order_types") or {}).get("force_entry") != "market":
    errs.append("force_entry order type is not market")
if (cfg.get("order_types") or {}).get("force_exit") != "market":
    errs.append("force_exit order type is not market")
if credit:
    if cfg.get("margin_mode") != "cross" or cfg.get("proxy_coin") != "BNFCR" or cfg.get("stake_currency") != "USDC":
        errs.append("credit mode config is not cross/BNFCR/USDC")
else:
    if cfg.get("margin_mode") != "isolated":
        errs.append("expected isolated margin")
    if cfg.get("proxy_coin"):
        errs.append("proxy_coin should be unset outside credit mode")
print("BAD:" + "; ".join(errs) if errs else f"OK:{mode}:{len(pairs)}:{cfg.get('margin_mode')}")
PY
)"
  if [[ "$CFG_CHECK" == OK:* ]]; then
    ok "Active config whitelist, force-entry, and margin mode (${CFG_CHECK#OK:})"
  elif [[ -n "$CFG_CHECK" ]]; then
    fail "Active trading config check failed: ${CFG_CHECK#BAD:}" "Re-run ./install.sh so the 39-coin whitelist and account-mode settings are rewritten."
  fi
fi

INIT_STATUS=""
if [[ -f "$HOME/.local/share/freqai-arena/initial_arena.json" ]]; then
  INIT_STATUS="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$HOME/.local/share/freqai-arena/initial_arena.json" 2>/dev/null || true)"
fi
if [[ "$INIT_STATUS" == "ok" ]]; then
  ok "Initial Arena test succeeded"
elif [[ -n "$INIT_STATUS" ]]; then
  fail "Initial Arena test status is '$INIT_STATUS'" "Re-run ./start.sh to resume or retry the initial Arena test."
else
  fail "Initial Arena test has not succeeded yet" "Run ./start.sh and wait for the fresh Arena test to finish."
fi

if [[ -f "$FREQTRADE_DIR/arena/active_winner_futures.json" ]]; then
  WINNER_DESC="$(python3 -c 'import json,sys; w=json.load(open(sys.argv[1])); print("%s / %s / %s" % (w.get("strategy_name", w.get("strategy_id")), w.get("model_name", w.get("model_id")), w.get("exit_mode")))' "$FREQTRADE_DIR/arena/active_winner_futures.json" 2>/dev/null || echo present)"
  ok "Active winner file present ($WINNER_DESC)"
else
  fail "Active winner file missing" "The shipped winner is not used. Re-run ./start.sh so the initial Arena test can select a winner."
fi

if [[ "$SKIP_DATA_MODEL" -eq 0 && -x "$VENV_PY" ]]; then
  DM_OUT="$("$VENV_PY" - <<'PY' 2>&1 || true
import json, os, pathlib
ft = pathlib.Path(os.environ["FREQTRADE_DIR"])
wp = ft / "arena" / "active_winner_futures.json"
w = json.loads(wp.read_text(encoding="utf-8"))
raw = w.get("model_path", "")
p = pathlib.Path(raw) if raw else (ft / "user_data/models/ft20_s03_catboost/catboost_s03_be_trail.cbm")
if not p.is_absolute():
    p = ft / p
elif not p.exists() and "user_data/models/" in str(p):
    p = ft / "user_data/models" / str(p).split("user_data/models/", 1)[1]
feat = ft / "arena/futures_top20/data/features_1h.parquet"
errs = []
if not p.is_file() or p.stat().st_size == 0:
    errs.append(f"trained model missing: {p}")
if not feat.is_file() or feat.stat().st_size == 0:
    errs.append(f"features_1h.parquet missing: {feat}")
if errs:
    print("BAD:" + "; ".join(errs))
else:
    print(f"OK:{w.get('strategy_id')}+{w.get('model_id')}+{w.get('exit_mode')}:{p.name}")
PY
)"
  if [[ "$DM_OUT" == OK:* ]]; then
    ok "Trained winner model & market data ready (${DM_OUT#OK:})"
  else
    fail "Market data / model check failed: ${DM_OUT#BAD:}" "Run ./start.sh (without --skip-bootstrap) to download data, run the initial Arena test, and train that test's winner."
  fi
fi

# 3. Secrets & config permissions
for sf in "$SECRETS_DIR/arena_db.env" "$SECRETS_DIR/binance_demo.env" "$FREQTRADE_DIR/pg_credentials.env"; do
  if [[ -f "$sf" ]]; then
    PERM="$(stat -c '%a' "$sf" 2>/dev/null || echo 000)"
    if [[ "$PERM" == "600" ]]; then
      ok "Secret file present with 0600 permissions: $(basename "$sf")"
    else
      fail "Secret file $(basename "$sf") has permissions $PERM (expected 600)" "Run: chmod 600 '$sf'"
    fi
  else
    fail "Missing secret file: $sf" "Re-run ./install.sh or ./scripts/restore.sh."
  fi
done

# 4. PostgreSQL connectivity & schema (freqai_arena + freqai_hub)
if [[ -x "$VENV_PY" && -f "$SECRETS_DIR/arena_db.env" ]]; then
  PG_ARENA="$("$VENV_PY" - <<PY 2>&1 || true
import pathlib, psycopg2
env = dict(l.split("=", 1) for l in pathlib.Path("$SECRETS_DIR/arena_db.env").read_text().splitlines() if "=" in l and not l.strip().startswith("#"))
conn = psycopg2.connect(host=env.get("ARENA_DB_HOST","127.0.0.1"), port=int(env.get("ARENA_DB_PORT","5432")), dbname=env.get("ARENA_DB_NAME","freqai_arena"), user=env.get("ARENA_DB_USER","arena_worker"), password=env.get("ARENA_DB_PASS",""), connect_timeout=5)
cur = conn.cursor()
cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
tables = {r[0] for r in cur.fetchall()}
need = {"arena_auto_workers","arena_code_bundles","arena_tournaments","ft20_extract_blobs","ft20_jobs","jobs","models","runs","strategies","workers"}
missing = sorted(need - tables)
cur.execute("SELECT count(*) FROM arena_auto_workers WHERE last_seen > NOW() - INTERVAL '120 seconds'")
w_online = cur.fetchone()[0]
conn.close()
if missing:
    print("MISSING:" + ",".join(missing))
else:
    print(f"OK:{len(tables)}:{w_online}")
PY
)"
  if [[ "$PG_ARENA" == OK:* ]]; then
    IFS=: read -r _ TCNT WCNT <<< "$PG_ARENA"
    ok "PostgreSQL freqai_arena connected ($TCNT tables verified, $WCNT worker(s) seen in last 120s)"
  else
    fail "PostgreSQL freqai_arena check failed: $PG_ARENA" "Ensure postgresql is running (sudo systemctl start postgresql) and re-run ./install.sh."
  fi
fi

if [[ -x "$VENV_PY" && -f "$FREQTRADE_DIR/pg_credentials.env" ]]; then
  PG_HUB="$("$VENV_PY" - <<PY 2>&1 || true
import pathlib, psycopg2
env = dict(l.split("=", 1) for l in pathlib.Path("$FREQTRADE_DIR/pg_credentials.env").read_text().splitlines() if "=" in l and not l.strip().startswith("#"))
conn = psycopg2.connect(host=env.get("PGHOST","127.0.0.1"), port=int(env.get("PGPORT","5432")), dbname=env.get("PGDATABASE","freqai_hub"), user=env.get("PGUSER","freqai"), password=env.get("PGPASSWORD",""), connect_timeout=5)
cur = conn.cursor()
cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
tables = {r[0] for r in cur.fetchall()}
need = {"bot_snapshots","experiment_runs","model_promotions","model_trainings"}
missing = sorted(need - tables)
conn.close()
if missing:
    print("MISSING:" + ",".join(missing))
else:
    print(f"OK:{len(tables)}")
PY
)"
  if [[ "$PG_HUB" == OK:* ]]; then
    ok "PostgreSQL freqai_hub connected (${PG_HUB#OK:} tables verified)"
  else
    fail "PostgreSQL freqai_hub check failed: $PG_HUB" "Ensure postgresql is running and re-run ./install.sh."
  fi
fi

# 5. Systemd services & timers
if [[ "$SKIP_SYSTEMD" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  ENABLED_SVCS=(
    freqai-arena-coordinator.service
    arena-orchestrator.service
    arena-worker.service
    freqai-ai-api.service
  )
  for s in "${ENABLED_SVCS[@]}"; do
    if systemctl --user is-active --quiet "$s"; then
      ok "Service active: $s"
    else
      fail "Service not active: $s" "Inspect logs: journalctl --user -u $s -n 40 --no-pager ; start with: systemctl --user start $s"
    fi
  done
  if systemctl --user is-active --quiet freqtrade-arena.service; then
    ok "Service active: freqtrade-arena.service ($MODE_LABEL)"
  else
    echo "[INFO] Trading bot freqtrade-arena.service is stopped (mode $MODE_LABEL). This is expected until the initial test succeeds and required confirmations are given."
  fi
  if systemctl --user is-active --quiet freqtrade-arena-live.service; then
    fail "Legacy freqtrade-arena-live.service is active; only freqtrade-arena.service may run" "Stop it: systemctl --user disable --now freqtrade-arena-live.service"
  else
    ok "Only one bot unit is used (legacy live unit is stopped)"
  fi

  ENABLED_TIMERS=(
    bnb-fee-keeper.timer
    freqtrade-arena-weekly.timer
    freqtrade-ft20-retrain.timer
    freqtrade-snapshot.timer
  )
  for t in "${ENABLED_TIMERS[@]}"; do
    if systemctl --user is-enabled --quiet "$t" && systemctl --user is-active --quiet "$t"; then
      ok "Timer enabled & active: $t"
    else
      fail "Timer not enabled/active: $t" "Enable with: systemctl --user enable --now $t"
    fi
  done

  if systemctl --user is-enabled --quiet freqtrade-arena-live.service 2>/dev/null; then
    fail "Legacy freqtrade-arena-live.service must stay disabled" "Disable: systemctl --user disable freqtrade-arena-live.service"
  else
    ok "Legacy live unit is disabled"
  fi
else
  echo "[INFO] Skipping live systemd --user checks (no user systemd bus or --skip-systemd set)."
  for u in freqai-arena-coordinator.service arena-orchestrator.service arena-worker.service freqai-ai-api.service freqtrade-arena.service freqtrade-arena-weekly.service freqtrade-arena-weekly.timer freqtrade-arena-live.service bnb-fee-keeper.timer freqtrade-ft20-retrain.timer freqtrade-snapshot.timer; do
    if [[ -f "$HOME/.config/systemd/user/$u" ]]; then
      ok "Unit file installed: $u"
    else
      fail "Unit file missing: $HOME/.config/systemd/user/$u" "Re-run ./install.sh."
    fi
  done
  if [[ ! -L "$HOME/.config/systemd/user/default.target.wants/freqtrade-arena-live.service" ]]; then
    ok "Safety check: freqtrade-arena-live.service is NOT enabled"
  else
    fail "Safety check: freqtrade-arena-live.service symlink exists in default.target.wants!" "Remove symlink immediately."
  fi
fi

# 6. WebUI check (:8080)
if [[ "$SKIP_WEBUI" -eq 0 ]]; then
  if curl -fsS --max-time 4 http://127.0.0.1:8080/api/v1/ping 2>/dev/null | grep -qi pong; then
    ok "Demo Bot WebUI / API responding on http://127.0.0.1:8080"
  else
    if systemctl --user is-active --quiet freqtrade-arena.service 2>/dev/null; then
      fail "Bot WebUI not responding on http://127.0.0.1:8080" "Check logs: journalctl --user -u freqtrade-arena.service -n 40 --no-pager"
    else
      echo "[INFO] WebUI is offline because the trading bot is stopped."
    fi
  fi
fi

echo "============================================================"
echo " Summary: $PASS OK, $FAIL FAIL"
echo "============================================================"
[[ "$FAIL" -eq 0 ]]
