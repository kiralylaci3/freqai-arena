#!/usr/bin/env python3
"""Stage 5: Separate LONG-ONLY Arena Competition (weekly walk-forward) + Creative Long Systems.
TEST ONLY — zero live changes.
Includes:
  A. Weekly Walk-Forward Long-Only Arena (4 swap-rule variants):
       - arena_std          : beats incumbent in both past sub-periods, no larger DD (min 15/5 trades)
       - arena_min_trades   : stricter min trades (25/10) + >= +2% net margin in both sub-periods
       - arena_sig          : requires past mean net > 0 with one-sided t >= 1.65 (p < 0.05 vs 0)
       - arena_cash_allowed : switches to CASH when no competitor is profitable in both past sub-periods
     Run on: Futures (39), Spot (31), and Futures+Spot Combined (70 coins, shared max 2).
  B. Creative low-parameter fixed-ahead long systems:
       - ens_vote2_nogate / ens_vote2_btc50 : >= 2 distinct long strategies firing on same coin within 2h
       - ens_vote3_nogate                   : >= 3 distinct long strategies firing on same coin within 2h
       - regime_switch_long                 : walk-forward best long per BTC regime (Trend / Bull-Range / Bear->CASH)
       - btc_led_impulse_long               : altcoin RS leaders in 12h window after BTC 4h impulse >= +1.5% (btc_dema50_up)
"""
import argparse
import json
import math
import pathlib
import sys
import time
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import a4lib as A
from stage2_existing12_gated import apply_gate

WEEK = 7 * A.DAY


def fast_sim_period(df: pd.DataFrame, a: int, b: int, closed_before: int | None = None) -> dict:
    """Fast exact-lot-size-free portfolio ranking sim ($350, max 2, 48.5%/slot, 1x) for weekly inner selection."""
    if df is None or len(df) == 0:
        return dict(trades=0, net_pct=0.0, dd=0.0, pf=0.0, tstat=0.0)
    tin = df["entry_time_ms"].values
    tex = df["exit_time_ms"].values
    m = (tin >= a) & (tin < b)
    if closed_before is not None:
        m &= (tex < closed_before)
    idx = np.flatnonzero(m)
    if len(idx) == 0:
        return dict(trades=0, net_pct=0.0, dd=0.0, pf=0.0, tstat=0.0)

    syms = df["symbol"].values
    rets = df["net"].values
    eq = A.START
    peak = A.START
    dd = 0.0
    active = []
    taken_rets = []
    gw = 0.0
    gl = 0.0
    for i in idx:
        t = int(tin[i])
        if active:
            closing = [x for x in active if x[0] <= t]
            if closing:
                closing.sort()
                active = [x for x in active if x[0] > t]
                for x in closing:
                    eq += x[2]
                    if eq > peak:
                        peak = eq
                    d = (peak - eq) / peak * 100.0
                    if d > dd:
                        dd = d
        s = syms[i]
        if len(active) >= 2 or any(x[1] == s for x in active):
            continue
        r = float(rets[i])
        pnl = eq * 0.485 * (r / 100.0)
        active.append((int(tex[i]), s, pnl))
        taken_rets.append(r)
        if pnl > 0:
            gw += pnl
        elif pnl < 0:
            gl += -pnl
    for x in sorted(active):
        eq += x[2]
        if eq > peak:
            peak = eq
        d = (peak - eq) / peak * 100.0
        if d > dd:
            dd = d
    n = len(taken_rets)
    if n >= 3:
        arr = np.array(taken_rets, dtype=float)
        sd = float(arr.std(ddof=1))
        tstat = float(arr.mean() / (sd / math.sqrt(n))) if sd > 1e-12 else (10.0 if arr.mean() > 0 else 0.0)
    else:
        tstat = 0.0
    pf = gw / gl if gl > 1e-12 else (10.0 if gw > 0 else 0.0)
    return dict(trades=n, net_pct=(eq / A.START - 1.0) * 100.0, dd=dd, pf=pf, tstat=tstat)


def build_competitor_pool(uname: str, ctx_fut: pd.DataFrame, ctx_spot: pd.DataFrame, smoke: bool = False) -> dict[str, pd.DataFrame]:
    """Build fixed-ahead diverse pool of long competitors from Stages 2–4 (zero hindsight selection!)."""
    pool = {}
    cols = ["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"]

    def add_df(cid: str, d: pd.DataFrame):
        if d is not None and len(d) >= 15:
            pool[cid] = d[cols].sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)

    # 1. Existing Arena strategies (Stage 2)
    if uname == "futures":
        strats = A.STRATS_12[:3] if smoke else A.STRATS_12
        gates = ["nogate", "btc_dema50_up"] if smoke else ["nogate", "btc_dema50_up", "coin_htf_up"]
        for s in strats:
            p = A.A2 / "preds" / f"{s}__be_trail.parquet"
            if not p.exists():
                continue
            df = pd.read_parquet(p)
            df = df[df["direction"] == 1].merge(ctx_fut, on=["symbol", "entry_time_ms"], how="inner")
            if smoke:
                df = df[df["symbol"].isin(ctx_fut["symbol"].unique())]
            for model, thr in (("catboost", 0.60), ("none_rules_only", None)):
                dm = df if model == "none_rules_only" else df[df[model].values >= thr]
                for g in gates:
                    add_df(f"ex12|{s}|be_trail|{model}_{thr}|{g}", apply_gate(dm, g))
    else:
        for p in sorted((A.A4 / "stage2").glob("spot_existing_*__be_trail.parquet")):
            s = p.stem.replace("spot_existing_", "").replace("__be_trail", "")
            df = pd.read_parquet(p)
            df = df[df["direction"] == 1].merge(ctx_spot, on=["symbol", "entry_time_ms"], how="inner")
            for model, thr in (("catboost", 0.60), ("none_rules_only", None)):
                dm = df if model == "none_rules_only" else df[df[model].values >= thr]
                for g in ("nogate", "btc_dema50_up"):
                    add_df(f"ex12spot|{s}|be_trail|{model}_{thr}|{g}", apply_gate(dm, g))
        # Ensure live spot s03 is in the pool
        p_s03 = A.SP_DIR / "spot_preds_s03_ema_trend_pullback__be_trail.parquet"
        if p_s03.exists():
            df = pd.read_parquet(p_s03)
            df = df[df["direction"] == 1].merge(ctx_spot, on=["symbol", "entry_time_ms"], how="inner")
            for g in ("nogate", "btc_dema50_up"):
                add_df(f"ex12spot|s03_ema_trend_pullback|be_trail|catboost_0.6|{g}", apply_gate(df[df["catboost"].values >= 0.60], g))

    # 2. New Long Strategies + Pooled ML (Stage 4)
    for p in sorted((A.A4 / "stage4").glob(f"preds_{uname}__*.parquet")):
        parts = p.stem.split("__")
        sname, em = parts[1], parts[2]
        if not smoke and em not in ("be_trail", "atr_trail", "fixed_rr", "time_stop"):
            continue
        df = pd.read_parquet(p)
        specs = [("none_rules_only", None), ("catboost", 0.60), ("catboost", 0.65)]
        if smoke:
            specs = [("none_rules_only", None), ("catboost", 0.60)]
        gates = ["nogate", "btc_dema50_up"]
        for model, thr in specs:
            dm = df if model == "none_rules_only" else df[df[model].values >= thr]
            for g in gates:
                add_df(f"new|{sname}|{em}|{model}_{thr}|{g}", apply_gate(dm, g))

    return pool


def run_weekly_long_arena(pool: dict[str, pd.DataFrame], incumbent_id: str, variant: str) -> tuple[pd.DataFrame, list[dict]]:
    """Simulate weekly walk-forward Long-Only Arena across the 16 OOS windows (P_START..P_END).
    Each week t: evaluates all competitors STRICTLY on past closed trades (< t) split into two
    independent past sub-periods:
      - past_p2 (check): [max(hist_start, t - 90d), t)   (or last 25% of available history if < 180d)
      - past_p1 (sel)  : [hist_start, past_p2_start)
    Replaces incumbent only when challenger beats incumbent after costs in BOTH past sub-periods
    with no larger drawdown (plus variant-specific min_trades / margin / significance / cash rules).
    """
    hist_start = int(A.BLOCKS[0][0])
    cids = sorted(pool.keys())
    if incumbent_id not in pool and cids:
        incumbent_id = cids[0]

    cur = incumbent_id
    swaps = []
    parts = []
    t = A.P_START
    week_idx = 0

    if variant == "arena_std":
        min_p1, min_p2, margin, req_tstat, allow_cash = 15, 5, 0.0, None, False
    elif variant == "arena_min_trades":
        min_p1, min_p2, margin, req_tstat, allow_cash = 25, 10, 2.0, None, False
    elif variant == "arena_sig":
        min_p1, min_p2, margin, req_tstat, allow_cash = 15, 5, 0.0, 1.65, False
    elif variant == "arena_cash_allowed":
        min_p1, min_p2, margin, req_tstat, allow_cash = 15, 5, 0.0, None, True
    else:
        raise ValueError(f"Unknown variant: {variant}")

    while t < A.P_END:
        t_next = min(t + WEEK, A.P_END)
        avail = t - hist_start
        # Split strictly past history into 2 non-overlapping sub-periods
        p2_len = min(90 * A.DAY, max(30 * A.DAY, avail // 4))
        p2_start = t - p2_len
        p1_start = max(hist_start, p2_start - 330 * A.DAY)

        if cur == "CASH":
            inc1 = dict(trades=0, net_pct=0.0, dd=0.0, pf=0.0, tstat=0.0)
            inc2 = dict(trades=0, net_pct=0.0, dd=0.0, pf=0.0, tstat=0.0)
        else:
            inc1 = fast_sim_period(pool[cur], p1_start, p2_start, closed_before=p2_start)
            inc2 = fast_sim_period(pool[cur], p2_start, t, closed_before=t)

        best_ch = None
        best_score = -1e9
        any_pos_both = False

        for cid in cids:
            d = pool[cid]
            m1 = fast_sim_period(d, p1_start, p2_start, closed_before=p2_start)
            if m1["trades"] < min_p1:
                continue
            m2 = fast_sim_period(d, p2_start, t, closed_before=t)
            if m2["trades"] < min_p2:
                continue
            if m1["net_pct"] > 0.0 and m2["net_pct"] > 0.0:
                any_pos_both = True
            if req_tstat is not None:
                m_all = fast_sim_period(d, p1_start, t, closed_before=t)
                if m_all["tstat"] < req_tstat:
                    continue
            # Swap rule: beats incumbent in BOTH past sub-periods with no larger DD
            dd1_cap = inc1["dd"] if inc1["trades"] > 0 else 15.0
            dd2_cap = inc2["dd"] if inc2["trades"] > 0 else 10.0
            beats_both = (
                m1["net_pct"] > inc1["net_pct"] + margin
                and m2["net_pct"] > inc2["net_pct"] + margin
                and m1["dd"] <= dd1_cap
                and m2["dd"] <= dd2_cap
            )
            if cur == "CASH":
                beats_both = (m1["net_pct"] > margin and m2["net_pct"] > margin and m1["dd"] <= 15.0 and m2["dd"] <= 10.0)
            if beats_both:
                sc = A.val_score(m1) + 0.5 * A.val_score(m2)
                if sc > best_score:
                    best_score = sc
                    best_ch = cid

        new_cur = cur
        if best_ch is not None and best_ch != cur:
            new_cur = best_ch
        elif allow_cash and not any_pos_both and (inc1["net_pct"] <= 0.0 or inc2["net_pct"] <= 0.0):
            new_cur = "CASH"

        if new_cur != cur:
            swaps.append({"week": week_idx, "at": A.bud(t), "from": cur, "to": new_cur})
            cur = new_cur

        if cur != "CASH":
            d = pool[cur]
            sub = d[(d["entry_time_ms"].values >= t) & (d["entry_time_ms"].values < t_next)]
            if len(sub):
                parts.append(sub)
        t = t_next
        week_idx += 1

    stitched = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(
        columns=["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"]
    )
    stitched = stitched.sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    return stitched, swaps


def build_voting_ensemble(uname: str, min_votes: int, em: str, gate: str) -> pd.DataFrame:
    """Confluence/Voting Long: enter LONG when >= min_votes distinct strategies from Stage 3 fire
    on the same coin within a 2-hour window (causal: looks back 2h <= current bar).
    """
    ext_p = A.A4 / "stage3" / f"new_long_{uname}_extract.parquet"
    df = pd.read_parquet(ext_p)
    df = apply_gate(df, gate)
    if len(df) == 0:
        return pd.DataFrame(columns=["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"])
    ex_col, net_col = f"exit_time_{em}", f"net_{em}"
    rows = []
    for sym, g in df.groupby("symbol", sort=False):
        g = g.sort_values("entry_time_ms").reset_index(drop=True)
        ts = g["entry_time_ms"].values.astype(np.int64)
        st = g["strategy"].values
        last_t = -10**18
        for i in range(len(g)):
            ti = int(ts[i])
            if ti - last_t < 6 * A.HOUR:
                continue
            # Count distinct strategies firing in [ti - 2h, ti]
            j = i
            seen = {st[i]}
            while j > 0 and ti - int(ts[j - 1]) <= 2 * A.HOUR:
                j -= 1
                seen.add(st[j])
            if len(seen) >= min_votes:
                last_t = ti
                r = g.iloc[i]
                rows.append({
                    "symbol": sym,
                    "entry_time_ms": ti,
                    "entry_px": float(r["entry_px"]),
                    "direction": 1,
                    "exit_time_ms": int(r[ex_col]),
                    "net": float(r[net_col]),
                })
    if not rows:
        return pd.DataFrame(columns=["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"])
    return pd.DataFrame(rows).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)


def build_regime_long_switcher(pool: dict[str, pd.DataFrame], btc_ctx: pd.DataFrame) -> pd.DataFrame:
    """Walk-forward Regime-Specific Long Picker:
    At each 30d OOS window, picks (using strictly prior closed trades):
      - best strategy during BTC Bull-Trend (btc_dema50_up & btc_adx25)
      - best strategy during BTC Bull-Range (btc_dema50_up & ~btc_adx25)
      - CASH during BTC Bear (~btc_dema50_up)
    """
    bmap = btc_ctx.set_index("close_time")[["btc_dema50_up", "btc_adx25"]]
    hist_start = int(A.BLOCKS[0][0])
    # Pre-tag each competitor with regime code: 1=bull_trend, 2=bull_range, 0=bear
    tagged = {}
    for cid, d in pool.items():
        if "|btc_dema50_up" in cid:
            continue  # use ungated base signals so regime split is clean
        reg_u = bmap["btc_dema50_up"].reindex(d["entry_time_ms"].values).fillna(False).values.astype(bool)
        reg_a = bmap["btc_adx25"].reindex(d["entry_time_ms"].values).fillna(False).values.astype(bool)
        rc = np.where(reg_u & reg_a, 1, np.where(reg_u & (~reg_a), 2, 0))
        dd = d.copy()
        dd["_reg"] = rc
        tagged[cid] = dd

    parts = []
    for ws, we in A.TEST_WINDOWS:
        for rcode in (1, 2):
            best_cid, best_sc = None, 0.0
            for cid, d in tagged.items():
                dr = d[d["_reg"].values == rcode]
                m = fast_sim_period(dr, hist_start, ws, closed_before=ws)
                if m["trades"] >= 15 and m["net_pct"] > 0.0:
                    sc = A.val_score(m)
                    if sc > best_sc:
                        best_sc = sc
                        best_cid = cid
            if best_cid is not None:
                d = tagged[best_cid]
                sub = d[(d["_reg"].values == rcode) & (d["entry_time_ms"].values >= ws) & (d["entry_time_ms"].values < we)]
                if len(sub):
                    parts.append(sub.drop(columns=["_reg"]))
    if not parts:
        return pd.DataFrame(columns=["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"])
    return pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)


def build_btc_led_long(uname: str, em: str) -> pd.DataFrame:
    """BTC-Led Impulse Long Trigger:
    When BTC has a strong causal 4h upward impulse (btc_ret_4h >= +1.5%) in a BTC bull regime (btc_dema50_up),
    allow altcoin longs for the next 12h among top-quartile RS altcoins (cs_rank_ret_4h >= 0.75, rsi_1h <= 70).
    """
    feat_p = (A.FT20_DIR / "data" / "features_1h.parquet") if uname == "futures" else (A.SP_DIR / "spot_features_1h.parquet")
    btc_f = pd.read_parquet(feat_p, columns=["close_time", "btc_ret_4h"]).drop_duplicates("close_time").sort_values("close_time")
    btc_ctx = pd.read_parquet(A.A4 / "data" / "btc_context_1h.parquet")[["close_time", "btc_dema50_up"]]
    bf = btc_f.merge(btc_ctx, on="close_time", how="inner")
    imp = (bf["btc_ret_4h"].values >= 1.5) & (bf["btc_dema50_up"].values)
    # Causal 12h active window after any impulse bar
    active_12h = pd.Series(imp.astype(int)).rolling(12, min_periods=1).max().values > 0
    allowed_ts = set(bf["close_time"].values[active_12h].astype(np.int64))

    ext_p = A.A4 / "stage3" / f"new_long_{uname}_extract.parquet"
    df = pd.read_parquet(ext_p)
    m = (
        df["entry_time_ms"].isin(allowed_ts)
        & (df["dir_cs_ret4"].values >= 0.75)
        & (df["rsi_1h"].values <= 70.0)
        & (df["symbol"].values != "BTCUSDC")
    )
    sub = df[m].copy()
    if len(sub) == 0:
        return pd.DataFrame(columns=["symbol", "entry_time_ms", "entry_px", "direction", "exit_time_ms", "net"])
    # Deduplicate same symbol+time across strategies
    sub = sub.drop_duplicates(subset=["symbol", "entry_time_ms"])
    ex_col, net_col = f"exit_time_{em}", f"net_{em}"
    out = pd.DataFrame({
        "symbol": sub["symbol"].values,
        "entry_time_ms": sub["entry_time_ms"].values.astype(np.int64),
        "entry_px": sub["entry_px"].values.astype(float),
        "direction": np.ones(len(sub), dtype=np.int8),
        "exit_time_ms": sub[ex_col].values.astype(np.int64),
        "net": sub[net_col].values.astype(float),
    })
    return out.sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    out_dir = A.A4 / "stage5"
    out_dir.mkdir(parents=True, exist_ok=True)
    A.log(f"[Stage 5] Building Separate Long-Only Arena & Creative Long Systems (smoke={args.smoke})...")

    ctx_fut = pd.read_parquet(A.A4 / "data" / "context_futures_1h.parquet")[
        ["symbol", "close_time", "btc_dema50_up", "btc_adx25", "coin_htf_up", "funding_low", "funding_neg", "vol_confirm"]
    ].rename(columns={"close_time": "entry_time_ms"})
    ctx_spot = pd.read_parquet(A.A4 / "data" / "context_spot_1h.parquet")[
        ["symbol", "close_time", "btc_dema50_up", "btc_adx25", "coin_htf_up", "vol_confirm"]
    ].rename(columns={"close_time": "entry_time_ms"})
    btc_ctx = pd.read_parquet(A.A4 / "data" / "btc_context_1h.parquet")

    pool_fut = build_competitor_pool("futures", ctx_fut, ctx_spot, smoke=args.smoke)
    pool_spot = build_competitor_pool("spot", ctx_fut, ctx_spot, smoke=args.smoke)
    # Combined 70-coin pool: union of futures & spot competitors (tagged by universe)
    pool_comb = {}
    for k, v in pool_fut.items():
        pool_comb["FUT::" + k] = v
    for k, v in pool_spot.items():
        pool_comb["SPOT::" + k] = v

    A.log(f"[Stage 5] Competitor pools: futures={len(pool_fut)}, spot={len(pool_spot)}, combined={len(pool_comb)}")

    meta = []
    variants = ["arena_std", "arena_cash_allowed"] if args.smoke else [
        "arena_std", "arena_min_trades", "arena_sig", "arena_cash_allowed"
    ]

    for uname, pool, inc_id in (
        ("futures", pool_fut, "ex12|s03_ema_trend_pullback|be_trail|catboost_0.6|nogate"),
        ("spot", pool_spot, "ex12spot|s03_ema_trend_pullback|be_trail|catboost_0.6|nogate"),
        ("combined", pool_comb, "FUT::ex12|s03_ema_trend_pullback|be_trail|catboost_0.6|nogate"),
    ):
        for var in variants:
            st_df, swaps = run_weekly_long_arena(pool, inc_id, var)
            sid = f"long_arena|{uname}|{var}"
            p_out = out_dir / f"long_arena__{uname}__{var}.parquet"
            st_df.to_parquet(p_out, index=False)
            meta.append({
                "id": sid,
                "universe": uname,
                "kind": "long_arena",
                "variant": var,
                "parquet": str(p_out),
                "n_swaps": len(swaps),
                "swaps_sample": swaps[:8],
                "n_rows": len(st_df),
            })
            A.log(f"[Stage 5] {sid}: rows={len(st_df)}, swaps={len(swaps)}")

    # Creative Long Systems on Futures and Spot (plus Combined 70-coin ensemble)
    creative_specs = []
    for uname in ("futures", "spot"):
        for mv, g, em in (
            (2, "nogate", "be_trail"),
            (2, "btc_dema50_up", "be_trail"),
            (2, "btc_dema50_up", "atr_trail"),
            (3, "nogate", "be_trail"),
        ):
            if args.smoke and (mv == 3 or em == "atr_trail"):
                continue
            df_v = build_voting_ensemble(uname, mv, em, g)
            sid = f"creative|{uname}|ens_vote{mv}_{em}_{g}"
            p_out = out_dir / f"creative__{uname}__ens_vote{mv}_{em}_{g}.parquet"
            df_v.to_parquet(p_out, index=False)
            creative_specs.append((sid, uname, "voting_ensemble", str(p_out), len(df_v)))

        df_reg = build_regime_long_switcher(pool_fut if uname == "futures" else pool_spot, btc_ctx)
        sid = f"creative|{uname}|regime_switch_long"
        p_out = out_dir / f"creative__{uname}__regime_switch_long.parquet"
        df_reg.to_parquet(p_out, index=False)
        creative_specs.append((sid, uname, "regime_switcher", str(p_out), len(df_reg)))

        for em in (("be_trail",) if args.smoke else ("be_trail", "atr_trail")):
            df_bl = build_btc_led_long(uname, em)
            sid = f"creative|{uname}|btc_led_impulse_{em}"
            p_out = out_dir / f"creative__{uname}__btc_led_impulse_{em}.parquet"
            df_bl.to_parquet(p_out, index=False)
            creative_specs.append((sid, uname, "btc_led_impulse", str(p_out), len(df_bl)))

    # Combined 70-coin voting ensemble (Futures + Spot vote>=2 in BTC bull)
    f_v2 = pd.read_parquet(out_dir / "creative__futures__ens_vote2_be_trail_btc_dema50_up.parquet")
    s_v2 = pd.read_parquet(out_dir / "creative__spot__ens_vote2_be_trail_btc_dema50_up.parquet")
    c_v2 = pd.concat([f_v2, s_v2], ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    p_cv2 = out_dir / "creative__combined__ens_vote2_be_trail_btc_dema50_up.parquet"
    c_v2.to_parquet(p_cv2, index=False)
    creative_specs.append(("creative|combined|ens_vote2_be_trail_btc_dema50_up", "combined", "voting_ensemble", str(p_cv2), len(c_v2)))

    # Combined 70-coin regime switcher
    df_creg = build_regime_long_switcher(pool_comb, btc_ctx)
    p_creg = out_dir / "creative__combined__regime_switch_long.parquet"
    df_creg.to_parquet(p_creg, index=False)
    creative_specs.append(("creative|combined|regime_switch_long", "combined", "regime_switcher", str(p_creg), len(df_creg)))

    for sid, uname, kind, p_out, nrows in creative_specs:
        meta.append({"id": sid, "universe": uname, "kind": kind, "variant": kind, "parquet": p_out, "n_rows": nrows})
        A.log(f"[Stage 5] {sid}: rows={nrows}")

    (out_dir / "stage5_meta.json").write_text(json.dumps(meta, indent=2))
    A.log(f"[Stage 5] Finished {len(meta)} Long-Arena & Creative systems in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
