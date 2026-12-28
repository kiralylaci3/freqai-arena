#!/usr/bin/env python3
"""
weekly_arena_long.py — Independent Weekly LONG Arena Competition (Spot 31 pairs).
Evaluates LONG candidates (L01..L10 rules-only with coin_htf_up + live exit modes)
with the sideways-market block (BTC ADX14 >= 20 OR coin ADX14 >= 25) applied.
Swaps ~/freqtrade/arena/active_winner_long.json and restarts freqtrade-arena-live-spot.service
ONLY when the #1 Selection challenger beats the current LONG winner after costs in BOTH
rolling Selection (~11m) and Check (~3m) periods with no larger max drawdown.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

BUDAPEST_TZ = ZoneInfo("Europe/Budapest")
FT_ROOT = pathlib.Path.home() / "freqtrade"
ARENA_DIR = FT_ROOT / "arena"
A4_DIR = FT_ROOT / "arena4"
STRAT_DIR = FT_ROOT / "user_data" / "strategies"
LONG_WINNER_PATH = ARENA_DIR / "active_winner_long.json"
SPOT_CFG_PATH = FT_ROOT / "user_data" / "config_arena_live_spot.json"
SPOT_SERVICE = "freqtrade-arena-live-spot.service"

for p in (str(STRAT_DIR), str(A4_DIR), str(ARENA_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import split_system_common as _ssc
import switch_demo_winner as switcher

LIVE_LONG_EXITS = ["be_trail"]  # Live-supported rules-only exit modes (extendable)
MIN_SEL_TRADES = 30
MIN_CHK_TRADES = 15


def now_bp() -> str:
    return datetime.now(BUDAPEST_TZ).isoformat(timespec="seconds")


def run_long_arena(
    tid: str,
    data_end_ms: int | None = None,
    smoke: bool = False,
    no_auto_switch: bool = False,
) -> dict:
    """Evaluate LONG candidates on rolling Selection/Check with sideways block; swap independently if better."""
    import a4lib as A

    spot_syms = A.load_spot_1m_into_G()
    active_long = json.loads(LONG_WINNER_PATH.read_text(encoding="utf-8")) if LONG_WINNER_PATH.exists() else {
        "strategy_id": "L05_vcp_breakout",
        "strategy_name": "VCP Breakout (Long)",
        "model_id": "rules_only",
        "model_name": "Rules (VCP + HTF)",
        "exit_mode": "be_trail",
        "rules_gate": "coin_htf_up",
        "val_thr": 0.60,
        "sideways_block": dict(_ssc.DEFAULT_SIDEWAYS_CFG),
    }
    sw_cfg = dict(active_long.get("sideways_block") or _ssc.DEFAULT_SIDEWAYS_CFG)

    ext_path = A4_DIR / "stage3" / "new_long_spot_extract.parquet"
    if not ext_path.exists():
        return {"status": "skipped", "reason": f"missing_extract:{ext_path}", "switched": False}

    df_all = pd.read_parquet(ext_path)
    if data_end_ms is None or data_end_ms > int(df_all["entry_time_ms"].max()) + 7 * A.DAY:
        end_ms = int(df_all["entry_time_ms"].max()) + A.HOUR
    else:
        end_ms = int(data_end_ms)

    chk_start = end_ms - 90 * A.DAY
    sel_start = chk_start - 330 * A.DAY

    # Apply sideways block strictly
    sw_mask = _ssc.sideways_ok(
        df_all["btc_adx14"].fillna(0.0).to_numpy(dtype=np.float64),
        df_all["coin_adx14"].fillna(0.0).to_numpy(dtype=np.float64),
        sw_cfg,
    )
    df_sw = df_all[sw_mask].copy()

    cur_sid = str(active_long.get("strategy_id", "L05_vcp_breakout"))
    cur_gate = str(active_long.get("rules_gate", "coin_htf_up"))
    cur_em = str(active_long.get("exit_mode", "be_trail"))

    candidates = []
    cur_eval = None
    strats = sorted(df_sw["strategy"].unique().tolist())
    if smoke:
        strats = [s for s in strats if s in ("L05_vcp_breakout", "L01_donchian_trend")]

    for sid in strats:
        for gate in ("coin_htf_up", "none"):
            sub = df_sw[df_sw["strategy"] == sid]
            if gate == "coin_htf_up":
                sub = sub[sub["coin_htf_up"] == True]
            if len(sub) < 10:
                continue
            for em in LIVE_LONG_EXITS:
                ex_col = f"exit_time_{em}"
                net_col = f"net_{em}"
                if ex_col not in sub.columns or net_col not in sub.columns:
                    continue
                ev_df = pd.DataFrame({
                    "symbol": sub["symbol"].values,
                    "entry_time_ms": sub["entry_time_ms"].values.astype(np.int64),
                    "exit_time_ms": sub[ex_col].values.astype(np.int64),
                    "net": sub[net_col].values.astype(float),
                    "entry_px": sub["entry_px"].values.astype(float),
                    "direction": np.ones(len(sub), dtype=int),
                })
                sel_m = A.period_eval(ev_df, sel_start, chk_start, spot_syms=spot_syms)
                chk_m = A.period_eval(ev_df, chk_start, end_ms, spot_syms=spot_syms)
                sc = A.val_score(sel_m)
                rec = {
                    "strategy_id": sid,
                    "strategy_name": f"{sid} (Long)",
                    "model_id": "rules_only",
                    "model_name": f"Rules ({gate})",
                    "exit_mode": em,
                    "rules_gate": gate,
                    "val_thr": 0.60,
                    "val_score": round(float(sc), 4),
                    "selection": sel_m,
                    "check": chk_m,
                }
                candidates.append(rec)
                if (sid, gate, em) == (cur_sid, cur_gate, cur_em):
                    cur_eval = rec

    candidates.sort(key=lambda r: r["val_score"], reverse=True)
    # Pick #1 selection challenger strictly on selection score
    best_ch = None
    for c in candidates:
        if c["selection"]["trades"] >= MIN_SEL_TRADES:
            best_ch = c
            break

    verdict = "keep_current_winner"
    qualifies = False
    reasons = []
    if best_ch is None or cur_eval is None:
        reasons.append("no_qualified_challenger_or_missing_current")
    elif (best_ch["strategy_id"], best_ch["rules_gate"], best_ch["exit_mode"]) == (cur_sid, cur_gate, cur_em):
        reasons.append("current_winner_is_already_best")
    else:
        v = A.arena_verdict(best_ch["selection"], best_ch["check"], cur_eval["selection"], cur_eval["check"],
                            min_sel=MIN_SEL_TRADES, min_chk=MIN_CHK_TRADES)
        qualifies = bool(v["passes"])
        reasons = list(v["reasons"])
        if qualifies:
            verdict = "challenger_better"

    out = {
        "status": "ok",
        "tournament_id": tid,
        "side": "long",
        "sideways_block": sw_cfg,
        "windows": {"sel_start_ms": sel_start, "chk_start_ms": chk_start, "end_ms": end_ms},
        "current_winner": cur_eval,
        "best_challenger": best_ch,
        "top5": candidates[:5],
        "verdict": verdict,
        "qualifies": qualifies,
        "reasons": reasons,
        "switched": False,
        "switch_reason": "verdict_keep_current_winner",
    }

    if verdict == "challenger_better" and qualifies and not smoke and not no_auto_switch:
        bc = best_ch
        prev = dict(active_long)
        new_payload = {
            "tournament_id": tid,
            "side": "long",
            "strategy_id": bc["strategy_id"],
            "strategy_name": bc["strategy_name"],
            "model_id": bc["model_id"],
            "model_name": bc["model_name"],
            "exit_mode": bc["exit_mode"],
            "rules_gate": bc["rules_gate"],
            "val_thr": bc["val_thr"],
            "sideways_block": sw_cfg,
            "p1_cum_net": bc["selection"]["net_pct"],
            "p1_max_dd": bc["selection"]["dd"],
            "p1_trades": bc["selection"]["trades"],
            "p2_cum_net": bc["check"]["net_pct"],
            "p2_max_dd": bc["check"]["dd"],
            "p2_trades": bc["check"]["trades"],
            "model_path": "",
            "updated_at": now_bp(),
        }
        try:
            switcher.atomic_write_json(LONG_WINNER_PATH.with_suffix(".json.prev"), prev)
            switcher.atomic_write_json(LONG_WINNER_PATH, new_payload)
            r_rst = subprocess.run(["systemctl", "--user", "restart", SPOT_SERVICE], capture_output=True, text=True, timeout=60)
            if r_rst.returncode != 0:
                raise RuntimeError(f"restart failed: {r_rst.stderr}")
            ok, hc = switcher.check_bot_health(
                config_path=SPOT_CFG_PATH,
                expected_strategy="GrokArenaSpotGenericV1",
                service_name=SPOT_SERVICE,
                allow_live_weekly_swap=True,
                wait_sec=90,
            )
            if not ok:
                raise RuntimeError(f"spot health check failed: {hc}")
            out["switched"] = True
            out["switch_reason"] = "challenger_passed_long_arena"
            out["new_winner"] = new_payload
            out["health_check"] = hc
        except Exception as e:
            switcher.atomic_write_json(LONG_WINNER_PATH, prev)
            subprocess.run(["systemctl", "--user", "restart", SPOT_SERVICE], capture_output=True, text=True, timeout=60)
            out["switched"] = False
            out["switch_reason"] = f"rollback:{type(e).__name__}:{e}"
    elif smoke:
        out["switch_reason"] = "smoke_mode_no_switch"
    elif no_auto_switch:
        out["switch_reason"] = "auto_switch_disabled_by_flag"
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    res = run_long_arena("dry_run_long", smoke=args.smoke or args.dry_run, no_auto_switch=True)
    print(json.dumps({k: v for k, v in res.items() if k != "top5"}, indent=2, default=str))
