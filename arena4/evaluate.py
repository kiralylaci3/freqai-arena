#!/usr/bin/env python3
"""Arena 4 (GB-108) Evaluator:
Judges ALL long-only candidates (Stage 2 existing 12 gated + Stage 4 10 new strategies x 4 exits x ML/rules x gates
+ Stage 5 Separate Weekly Long-Only Arena & Creative Long Systems) on Futures (39), Spot (31), and Combined (70):
  1. Arena-style two independent periods (selection 2025-11-02..2026-09-28, check = last 90d), 2% UTC DLL.
  2. 16 OOS 30d windows ($350, max 2, 1x, 2% UTC DLL) + trades/day.
  3. Combined portfolio effect: Candidate LONG + live s03 SHORT (shared max 2, 2% UTC DLL) vs live s03 full.
  4. Random-entry significance (weekly block bootstrap p-value, 1000 draws) + Monte Carlo (p5, dd95, median).
  5. Strict walk-forward winner selection (chosen on selection period ONLY, zero hindsight).
Writes ~/freqtrade/arena4/results.json and ~/freqtrade/arena4/RESULTS.md.
"""
import argparse
import json
import pathlib
import sys
import time
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import a4lib as A
from stage2_existing12_gated import apply_gate

FUT_GATES_NEW = ["nogate", "btc_dema50_up", "btc_adx25", "btc_dema50_up_adx25", "coin_htf_up", "funding_low", "vol_confirm"]
SPOT_GATES_NEW = ["nogate", "btc_dema50_up", "btc_adx25", "btc_dema50_up_adx25", "coin_htf_up", "vol_confirm"]
ML_SPECS_NEW = [
    ("none_rules_only", None),
    ("catboost", 0.55),
    ("catboost", 0.60),
    ("catboost", 0.65),
    ("catboost", 0.70),
    ("catboost_reg", 0.0),
    ("catboost_reg", 0.25),
    ("catboost_reg", 0.50),
]


def load_rand_pool(uname: str, em: str) -> dict:
    p = A.A4 / "stage3" / f"rand_{uname}_long.parquet"
    if not p.exists():
        return {}
    col = f"net_{em}"
    df = pd.read_parquet(p)
    if col not in df.columns:
        col = "net_be_trail"
    out = {}
    for sym, g in df.groupby("symbol", sort=False):
        g = g.sort_values("entry_time_ms")
        out[str(sym)] = (g["entry_time_ms"].values.astype(np.int64), g[col].values.astype(float))
    return out


def load_live_baselines(spot_syms):
    p_fut = A.A2 / "preds" / "s03_ema_trend_pullback__be_trail.parquet"
    df_f = pd.read_parquet(p_fut)
    live_full = df_f[df_f["catboost"].values >= 0.60].copy()
    live_fut_long = live_full[live_full["direction"].values == 1].copy()
    live_fut_short = live_full[live_full["direction"].values == -1].copy()

    p_sp = A.SP_DIR / "spot_preds_s03_ema_trend_pullback__be_trail.parquet"
    if p_sp.exists():
        df_s = pd.read_parquet(p_sp)
        live_spot_long = df_s[(df_s["direction"].values == 1) & (df_s["catboost"].values >= 0.60)].copy()
    else:
        live_spot_long = pd.DataFrame(columns=["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"])
    cols = ["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"]
    live_comb_long = pd.concat([live_fut_long[cols], live_spot_long[cols]], ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    return live_full, live_fut_long, live_fut_short, live_spot_long, live_comb_long


def load_candidate_df(rec: dict, ctx_fut: pd.DataFrame, ctx_spot: pd.DataFrame) -> pd.DataFrame:
    uname = rec["universe"]
    fam = rec["family"]
    s = rec["strategy"]
    em = rec["exit"]
    model = rec["model"]
    thr = rec["thr"]
    gate = rec["gate"]

    if fam == "existing12":
        if uname == "futures":
            df = pd.read_parquet(A.A2 / "preds" / f"{s}__{em}.parquet")
            df = df[df["direction"] == 1].copy()
            df = df.merge(ctx_fut, on=["symbol", "entry_time_ms"], how="inner")
        else:
            p = A.A4 / "stage2" / f"spot_existing_{s}__be_trail.parquet"
            if not p.exists():
                p = A.SP_DIR / "spot_preds_s03_ema_trend_pullback__be_trail.parquet"
            df = pd.read_parquet(p)
            df = df[df["direction"] == 1].copy()
            df = df.merge(ctx_spot, on=["symbol", "entry_time_ms"], how="inner")
    else:
        p = A.A4 / "stage4" / f"preds_{uname}__{s}__{em}.parquet"
        df = pd.read_parquet(p)

    if model == "none_rules_only":
        d_m = df
    elif model.endswith("_reg"):
        d_m = df[df[model].values > thr]
    else:
        d_m = df[df[model].values >= thr]
    return apply_gate(d_m, gate).copy()


def scan_stage4(uname: str, spot_syms, smoke: bool = False) -> list[dict]:
    sel_a, sel_b = A.PERIODS["selection"]
    chk_a, chk_b = A.PERIODS["check"]
    gates = ["nogate", "btc_dema50_up"] if smoke else (FUT_GATES_NEW if uname == "futures" else SPOT_GATES_NEW)
    ml_specs = [("none_rules_only", None), ("catboost", 0.60)] if smoke else ML_SPECS_NEW
    records = []
    for p in sorted((A.A4 / "stage4").glob(f"preds_{uname}__*.parquet")):
        parts = p.stem.split("__")
        sname, em = parts[1], parts[2]
        df = pd.read_parquet(p)
        if len(df) < 10:
            continue
        for model, thr in ml_specs:
            if model == "none_rules_only":
                d_m = df
            elif model.endswith("_reg"):
                d_m = df[df[model].values > thr]
            else:
                d_m = df[df[model].values >= thr]
            if len(d_m) < 10:
                continue
            for g in gates:
                dg = apply_gate(d_m, g)
                if len(dg) < 10:
                    continue
                ms = A.period_eval(dg, sel_a, sel_b, dll=A.DLL_PCT, spot_syms=(spot_syms if uname == "spot" else None))
                mc = A.period_eval(dg, chk_a, chk_b, dll=A.DLL_PCT, spot_syms=(spot_syms if uname == "spot" else None))
                cid = f"new|{sname}|{em}|{model}_{thr}|{g}"
                records.append({
                    "id": cid,
                    "universe": uname,
                    "family": "new_long",
                    "strategy": sname,
                    "exit": em,
                    "model": model,
                    "thr": thr,
                    "gate": g,
                    "sel_score": round(A.val_score(ms), 4),
                    "selection": ms,
                    "check": mc,
                })
    return records


def combine_with_live_short(cand_long: pd.DataFrame, live_short: pd.DataFrame) -> pd.DataFrame:
    cols = ["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"]
    s_df = live_short[cols].copy(); s_df["prio"] = 0
    l_df = cand_long[cols].copy(); l_df["prio"] = 1
    return pd.concat([s_df, l_df], ignore_index=True).sort_values(["entry_time_ms", "prio", "symbol"]).reset_index(drop=True)


def deep_eval_candidate(rec: dict, df_cand: pd.DataFrame, base_sel: dict, base_chk: dict,
                        live_short: pd.DataFrame, live_full_sel: dict, live_full_chk: dict,
                        rand_pools: dict, spot_syms, smoke: bool = False) -> dict:
    uname = rec["universe"]
    sp_set = spot_syms if uname in ("spot", "combined") else None
    ev16 = A.evaluate_16w(df_cand, dll=A.DLL_PCT, spot_syms=sp_set)
    verd = A.arena_verdict(rec["selection"], rec["check"], base_sel, base_chk)
    in16 = df_cand[(df_cand.entry_time_ms >= A.P_START) & (df_cand.entry_time_ms < A.P_END)].reset_index(drop=True)

    em_key = rec.get("exit", "be_trail")
    if em_key not in A.EXITS_4:
        em_key = "be_trail"
    if uname == "combined":
        rpool = {**rand_pools.get(("futures", em_key), {}), **rand_pools.get(("spot", em_key), {})}
    else:
        rpool = rand_pools.get((uname, em_key), {})
    nboot = 200 if smoke else 1000
    nmc = 100 if smoke else 400
    sig = A.sig_vs_random(in16, rpool, nboot=nboot, seed=42)
    mc = A.mc_eval_fast(in16, nmc=nmc, seed=7)

    comb_df = combine_with_live_short(df_cand, live_short)
    sel_a, sel_b = A.PERIODS["selection"]
    chk_a, chk_b = A.PERIODS["check"]
    comb_sel = A.period_eval(comb_df, sel_a, sel_b, dll=A.DLL_PCT, spot_syms=spot_syms)
    comb_chk = A.period_eval(comb_df, chk_a, chk_b, dll=A.DLL_PCT, spot_syms=spot_syms)
    comb_16 = A.evaluate_16w(comb_df, dll=A.DLL_PCT, spot_syms=spot_syms)
    comb_verd = A.arena_verdict(comb_sel, comb_chk, live_full_sel, live_full_chk)

    is_reliable = (
        verd["passes"]
        and ev16["pos_windows"] >= 9
        and (sig.get("p") is not None and sig["p"] < 0.05)
        and (mc.get("p5") is not None and mc["p5"] > -25.0)
    )
    return {
        **rec,
        "verdict_vs_live_long": verd,
        "ev16": {k: v for k, v in ev16.items() if k != "per_window"},
        "sig": sig,
        "mc": mc,
        "combined_with_live_short": {
            "selection": comb_sel,
            "check": comb_chk,
            "ev16_restart_net": comb_16["restart_net_pct"],
            "ev16_cont_net": comb_16["continuous_net_pct"],
            "ev16_pos_windows": comb_16["pos_windows"],
            "ev16_dd": comb_16["overall_dd"],
            "ev16_tpd": comb_16["trades_per_day"],
            "verdict_vs_live_full": comb_verd,
        },
        "reliable": bool(is_reliable),
    }


def write_markdown(res: dict, out_path: pathlib.Path):
    bt = chr(96)
    lines = [
        "# Arena 4 (GB-108) — Overnight Long-Only Strategy & Long Arena Results",
        "",
        f"- Generated: {bt}{res['generated_budapest']}{bt}",
        f"- Selection period: {bt}{res['periods']['selection'][0]}{bt} .. {bt}{res['periods']['selection'][1]}{bt} (330d)",
        f"- Check period: {bt}{res['periods']['check'][0]}{bt} .. {bt}{res['periods']['check'][1]}{bt} (last 90d)",
        "- Portfolio: $350 start, max 2 open positions, 97% utilization, 1x leverage, 2% UTC daily loss limit.",
        "- Costs: Futures 0.15% RT + exact historical funding; Spot 0.20% RT (0.10%/side), no funding.",
        "- Reliable bar: beats live long in BOTH Arena periods without larger DD, positive in >= 9/16 OOS windows, random-entry p < 0.05, MC 5th percentile > -25%.",
        "",
        "## 1. Baselines (Live s03 catboost>=0.60, be_trail, 2% UTC DLL)",
        "",
        "| Baseline | Selection Net% (DD%, n) | Check Net% (DD%, n) | 16w Restart% | 16w Cont% | Pos Win | Trades/day |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for bname, b in res["baselines"].items():
        s, c, e = b["selection"], b["check"], b["ev16"]
        lines.append(
            f"| {bt}{bname}{bt} | {s['net_pct']:+.2f}% ({s['dd']:.1f}%, {s['trades']}) | "
            f"{c['net_pct']:+.2f}% ({c['dd']:.1f}%, {c['trades']}) | "
            f"{e['restart_net_pct']:+.2f}% | {e['continuous_net_pct']:+.2f}% | "
            f"{e['pos_windows']}/16 | {e['trades_per_day']:.2f} |"
        )

    for uname in ("futures", "spot"):
        u = res[uname]
        lines += [
            "",
            f"## 2. {uname.upper()} Individual Long-Only Candidates ({u['total_candidates_tested']} tested)",
            "",
            f"- Passed both Arena periods vs live long side: **{u['n_passed_arena']}**",
            f"- Passed full RELIABLE bar: **{u['n_reliable']}**",
            "",
            "### Walk-Forward #1 Pick (chosen strictly by Selection period score, zero hindsight)",
            "",
        ]
        wf = u.get("wf_winner")
        if wf:
            s, c, e, sg, mc, cb = wf["selection"], wf["check"], wf["ev16"], wf["sig"], wf["mc"], wf["combined_with_live_short"]
            v_str = "PASS" if wf["verdict_vs_live_long"]["passes"] else "FAIL"
            cb_str = "PASS" if cb["verdict_vs_live_full"]["passes"] else "FAIL"
            rel_str = "YES" if wf["reliable"] else "NO"
            lines += [
                f"- **Candidate:** {bt}{wf['id']}{bt}",
                f"- **Selection:** {s['net_pct']:+.2f}% (DD {s['dd']:.1f}%, n={s['trades']}, {s['trades_per_day']:.2f}/day) | **Check (90d):** {c['net_pct']:+.2f}% (DD {c['dd']:.1f}%, n={c['trades']}, {c['trades_per_day']:.2f}/day)",
                f"- **Arena Verdict vs Live Long:** {bt}{v_str}{bt} ({", ".join(wf["verdict_vs_live_long"]["reasons"])})",
                f"- **16 OOS Windows:** Restart {e['restart_net_pct']:+.2f}%, Cont {e['continuous_net_pct']:+.2f}%, Pos {e['pos_windows']}/16, DD {e['overall_dd']:.1f}%, {e['trades_per_day']:.2f}/day",
                f"- **Significance vs Random:** p = {bt}{sg.get('p')}{bt} | **MC:** p5 = {bt}{mc.get('p5')}%{bt}, median = {bt}{mc.get('median')}%{bt}, dd95 = {bt}{mc.get('dd95')}%{bt}",
                f"- **Combined (+ Live s03 Short):** Sel {cb['selection']['net_pct']:+.2f}% (DD {cb['selection']['dd']:.1f}%), Chk {cb['check']['net_pct']:+.2f}% (DD {cb['check']['dd']:.1f}%), 16w Restart {cb['ev16_restart_net']:+.2f}%, vs Live Full: {bt}{cb_str}{bt}",
                f"- **RELIABLE:** {bt}{rel_str}{bt}",
            ]
        else:
            lines.append("- No eligible candidate met minimum selection trade count.")

        lines += [
            "",
            f"### Top {uname.upper()} Individual Candidates",
            "",
            "| Candidate | Sel Net% (DD%, n) | Chk Net% (DD%, n) | 16w Rest% | PosW | T/day | p-val | MC p5% | Comb+Short 16w% | Arena | Reliable |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|",
        ]
        for r in u["top_evaluated"]:
            s, c, e, sg, mc, cb = r["selection"], r["check"], r["ev16"], r["sig"], r["mc"], r["combined_with_live_short"]
            ap = "PASS" if r["verdict_vs_live_long"]["passes"] else "FAIL"
            rl = "YES" if r["reliable"] else "NO"
            lines.append(
                f"| {bt}{r['id']}{bt} | {s['net_pct']:+.1f}% ({s['dd']:.1f}%, {s['trades']}) | "
                f"{c['net_pct']:+.1f}% ({c['dd']:.1f}%, {c['trades']}) | {e['restart_net_pct']:+.1f}% | "
                f"{e['pos_windows']}/16 | {e['trades_per_day']:.2f} | {sg.get('p')} | {mc.get('p5')} | "
                f"{cb['ev16_restart_net']:+.1f}% | {ap} | {rl} |"
            )

    # Section 3: Long Arena & Creative Systems
    la = res.get("long_arena_and_creative", [])
    lines += [
        "",
        "## 3. Long Arena (Weekly Walk-Forward Competition) & Creative Long Systems",
        "",
        "Covers Futures (39), Spot (31), and Combined (70 coins, shared max 2). Weekly Long Arena uses strictly past closed trades (< t) with two-period swap rules.",
        "",
        "| System | Univ | Swaps | Sel Net% (DD%, n) | Chk Net% (DD%, n) | 16w Rest% | PosW | T/day | p-val | MC p5% | Comb+Short 16w% | Comb Verdict | Arena | Reliable |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|:---:|",
    ]
    for r in la:
        s, c, e, sg, mc, cb = r["selection"], r["check"], r["ev16"], r["sig"], r["mc"], r["combined_with_live_short"]
        ap = "PASS" if r["verdict_vs_live_long"]["passes"] else "FAIL"
        cp = "PASS" if cb["verdict_vs_live_full"]["passes"] else "FAIL"
        rl = "YES" if r["reliable"] else "NO"
        sw = r.get("n_swaps", "-")
        lines.append(
            f"| {bt}{r['id']}{bt} | {r['universe']} | {sw} | {s['net_pct']:+.1f}% ({s['dd']:.1f}%, {s['trades']}) | "
            f"{c['net_pct']:+.1f}% ({c['dd']:.1f}%, {c['trades']}) | {e['restart_net_pct']:+.1f}% | "
            f"{e['pos_windows']}/16 | {e['trades_per_day']:.2f} | {sg.get('p')} | {mc.get('p5')} | "
            f"{cb['ev16_restart_net']:+.1f}% | {cp} | {ap} | {rl} |"
        )

    lines += [
        "",
        "## 4. Final Single Recommendation",
        "",
        res["recommendation"],
        "",
    ]
    out_path.write_text("\n".join(lines))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    A.log(f"[Evaluate] Starting Arena 4 evaluation (smoke={args.smoke})...")

    spot_syms = A.load_spot_1m_into_G()
    live_full, live_fut_long, live_fut_short, live_spot_long, live_comb_long = load_live_baselines(spot_syms)

    sel_a, sel_b = A.PERIODS["selection"]
    chk_a, chk_b = A.PERIODS["check"]

    baselines = {}
    for bname, bdf, sp in (
        ("live_fut_long", live_fut_long, None),
        ("live_fut_full", live_full, None),
        ("live_fut_short", live_fut_short, None),
        ("live_spot_long", live_spot_long, spot_syms),
        ("live_comb_long", live_comb_long, spot_syms),
    ):
        ev16 = A.evaluate_16w(bdf, dll=A.DLL_PCT, spot_syms=sp)
        baselines[bname] = {
            "selection": A.period_eval(bdf, sel_a, sel_b, dll=A.DLL_PCT, spot_syms=sp),
            "check": A.period_eval(bdf, chk_a, chk_b, dll=A.DLL_PCT, spot_syms=sp),
            "ev16": {k: v for k, v in ev16.items() if k != "per_window"},
        }
        A.log(f"[Evaluate] Baseline {bname}: sel={baselines[bname]['selection']['net_pct']:+.2f}%, chk={baselines[bname]['check']['net_pct']:+.2f}%, 16w={ev16['restart_net_pct']:+.2f}%")

    ctx_fut = pd.read_parquet(A.A4 / "data" / "context_futures_1h.parquet")[
        ["symbol", "close_time", "btc_dema50_up", "btc_adx25", "coin_htf_up", "funding_low", "funding_neg", "vol_confirm"]
    ].rename(columns={"close_time": "entry_time_ms"})
    ctx_spot = pd.read_parquet(A.A4 / "data" / "context_spot_1h.parquet")[
        ["symbol", "close_time", "btc_dema50_up", "btc_adx25", "coin_htf_up", "vol_confirm"]
    ].rename(columns={"close_time": "entry_time_ms"})

    rand_pools = {}
    for uname in ("futures", "spot"):
        for em in A.EXITS_4:
            rand_pools[(uname, em)] = load_rand_pool(uname, em)

    out = {
        "generated_budapest": A.now_bud(),
        "smoke": args.smoke,
        "periods": {k: [A.bud(a), A.bud(b)] for k, (a, b) in A.PERIODS.items()},
        "baselines": baselines,
    }

    reliable_all = []
    for uname in ("futures", "spot"):
        s2_p = A.A4 / "stage2" / (f"{uname}_existing12_summary.json" if uname == "futures" else "spot_existing_summary.json")
        recs = json.loads(s2_p.read_text()) if s2_p.exists() else []
        recs += scan_stage4(uname, spot_syms, smoke=args.smoke)
        base_b = baselines["live_fut_long" if uname == "futures" else "live_spot_long"]
        base_sel, base_chk = base_b["selection"], base_b["check"]

        passers = []
        eligible_wf = []
        for r in recs:
            v = A.arena_verdict(r["selection"], r["check"], base_sel, base_chk)
            r["passes_arena"] = v["passes"]
            if v["passes"]:
                passers.append(r)
            if r["selection"]["trades"] >= 30:
                eligible_wf.append(r)

        eligible_wf.sort(key=lambda x: x["sel_score"], reverse=True)
        passers.sort(key=lambda x: x["sel_score"], reverse=True)

        to_deep = []
        seen = set()
        for r in (eligible_wf[:8] + passers[:12]):
            if r["id"] not in seen:
                seen.add(r["id"])
                to_deep.append(r)
        if not to_deep and recs:
            recs_sorted = sorted(recs, key=lambda x: x["sel_score"], reverse=True)
            to_deep = recs_sorted[:5]

        deep_results = []
        for r in to_deep:
            df_c = load_candidate_df(r, ctx_fut, ctx_spot)
            dr = deep_eval_candidate(
                r, df_c, base_sel, base_chk, live_fut_short,
                baselines["live_fut_full"]["selection"], baselines["live_fut_full"]["check"],
                rand_pools, spot_syms, smoke=args.smoke,
            )
            deep_results.append(dr)
            if dr["reliable"]:
                reliable_all.append(dr)

        wf_winner = None
        if eligible_wf:
            wf_id = eligible_wf[0]["id"]
            wf_winner = next((d for d in deep_results if d["id"] == wf_id), None)

        out[uname] = {
            "total_candidates_tested": len(recs),
            "n_passed_arena": len(passers),
            "n_reliable": sum(1 for d in deep_results if d["reliable"]),
            "wf_winner": wf_winner,
            "top_evaluated": deep_results,
        }
        A.log(f"[Evaluate] {uname}: tested={len(recs)}, passed_arena={len(passers)}, reliable={out[uname]['n_reliable']}")

    # Stage 5: Separate Long-Only Arena & Creative Long Systems
    s5_meta_p = A.A4 / "stage5" / "stage5_meta.json"
    s5_results = []
    if s5_meta_p.exists():
        for item in json.loads(s5_meta_p.read_text()):
            p_pq = pathlib.Path(item["parquet"])
            if not p_pq.exists():
                continue
            df_s5 = pd.read_parquet(p_pq)
            uname = item["universe"]
            sp_set = spot_syms if uname in ("spot", "combined") else None
            ms = A.period_eval(df_s5, sel_a, sel_b, dll=A.DLL_PCT, spot_syms=sp_set)
            mc = A.period_eval(df_s5, chk_a, chk_b, dll=A.DLL_PCT, spot_syms=sp_set)
            bkey = "live_fut_long" if uname == "futures" else ("live_spot_long" if uname == "spot" else "live_comb_long")
            base_b = baselines[bkey]
            rec = {
                "id": item["id"],
                "universe": uname,
                "family": item["kind"],
                "strategy": item["variant"],
                "exit": "atr_trail" if "atr_trail" in item["id"] else "be_trail",
                "n_swaps": item.get("n_swaps", "-"),
                "sel_score": round(A.val_score(ms), 4),
                "selection": ms,
                "check": mc,
            }
            dr = deep_eval_candidate(
                rec, df_s5, base_b["selection"], base_b["check"], live_fut_short,
                baselines["live_fut_full"]["selection"], baselines["live_fut_full"]["check"],
                rand_pools, spot_syms, smoke=args.smoke,
            )
            s5_results.append(dr)
            if dr["reliable"]:
                reliable_all.append(dr)
        A.log(f"[Evaluate] Stage 5 Long Arena & Creative evaluated: {len(s5_results)}, reliable={sum(1 for x in s5_results if x['reliable'])}")
    out["long_arena_and_creative"] = s5_results

    # Single clear final recommendation across ALL stages (2-5)
    if reliable_all:
        # Prefer walk-forward systems (long_arena / regime_switcher / wf_winner) or highest sel_score
        reliable_all.sort(key=lambda x: (1 if x["family"] in ("long_arena", "regime_switcher", "voting_ensemble") else 0, x["sel_score"]), reverse=True)
        best = reliable_all[0]
        cb = best["combined_with_live_short"]
        out["recommendation"] = (
            f"**PASS — RECOMMENDED LONG SETUP:** `{best['id']}` ({best['universe']}, family={best['family']}). "
            f"Passed ALL criteria: Selection {best['selection']['net_pct']:+.2f}% (DD {best['selection']['dd']:.1f}%), "
            f"Check {best['check']['net_pct']:+.2f}% (DD {best['check']['dd']:.1f}%), "
            f"16w Restart {best['ev16']['restart_net_pct']:+.2f}% ({best['ev16']['pos_windows']}/16 positive windows, {best['ev16']['trades_per_day']:.2f}/day), "
            f"p={best['sig'].get('p')}, MC p5={best['mc'].get('p5')}%. "
            f"Combined with live s03 short: 16w Restart {cb['ev16_restart_net']:+.2f}% (vs live full verdict: {'PASS' if cb['verdict_vs_live_full']['passes'] else 'FAIL'}). "
            f"Total reliable setups found: {len(reliable_all)}."
        )
    else:
        out["recommendation"] = (
            "**NO SETUP PASSED ALL CRITERIA.** None of the individual strategies, gated existing strategies, "
            "weekly Long Arena variants, or creative long systems simultaneously beat live s03 long in both Arena periods "
            "without larger DD, stayed positive in >=9/16 windows, achieved p < 0.05 vs random, and kept MC p5 > -25%. "
            "Do NOT deploy a new live long strategy automatically; review the top candidates in Sections 2 and 3 before any live deployment."
        )

    (A.A4 / "results.json").write_text(json.dumps(out, indent=2))
    write_markdown(out, A.A4 / "RESULTS.md")
    A.log(f"[Evaluate] Finished in {time.time()-t0:.1f}s -> {A.A4 / 'RESULTS.md'}")


if __name__ == "__main__":
    main()